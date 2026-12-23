# Copyright (c) 2026, efeone and contributors
# For license information, please see license.txt

import csv
import os
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter, OrderedDict
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import today

PAYMENT_ENTRY_DOCTYPE = "Amazon Payment Entry"
PE_FILE_FIELD = "payment_file"
PE_TXT_XML_FIELD = "payment_file_txtxml"
PE_DATE_FIELD = "posting_date"
PE_COMPANY_FIELD = "company"
PE_MODE_FIELD = "mode_of_payment"


class AmazonSettlementConverter(Document):
    def validate(self):
        if self.settlement_file:
            ext = os.path.splitext(self.settlement_file)[1].lower()
            if ext not in (".txt", ".xml"):
                frappe.throw(_("Only Amazon settlement files (.txt or .xml) are supported."))

    def on_update(self):
        '''
            Convert automatically when the document is saved with a new settlement file.
        '''
        if not self.settlement_file:
            return
        if not self.converted_file or self.has_value_changed("settlement_file"):
            self.convert_settlement_file()

    def convert_settlement_file(self):
        '''
            Convert the attached settlement file to the Amazon Transactions CSV
            and attach the result in `converted_file`.
        '''
        source = frappe.get_doc("File", {"file_url": self.settlement_file})

        try:
            csv_text, info = convert_file(source.get_full_path())
        except Exception:
            frappe.log_error(frappe.get_traceback(), "Amazon Settlement Conversion Error")
            frappe.throw(_("Could not convert this file. Check that it is an Amazon settlement .txt or .xml report."))

        if self.converted_file:
            old = frappe.db.get_value(
                "File", {"file_url": self.converted_file, "attached_to_name": self.name}
            )
            if old:
                frappe.delete_doc("File", old, ignore_permissions=True)

        base = os.path.splitext(os.path.basename(source.file_name))[0]
        out = frappe.get_doc({
            "doctype": "File",
            "file_name": f"{base}_converted.csv",
            "attached_to_doctype": self.doctype,
            "attached_to_name": self.name,
            "attached_to_field": "converted_file",
            "is_private": 1,
            "content": csv_text.encode("utf-8"),
        }).insert(ignore_permissions=True)

        self.db_set("converted_file", out.file_url, update_modified=False)

        if info["matches"]:
            frappe.msgprint(
                _("Converted {0} rows. Totals match the settlement total.").format(info["rows"]),
                indicator="green", alert=True,
            )
        else:
            frappe.msgprint(
                _("Converted {0} rows, but totals do not match. Rows total: {1}, Amazon total: {2}.")
                .format(info["rows"], info["sum_of_rows"], info["amazon_total"]),
                indicator="orange", alert=True,
            )

    @frappe.whitelist()
    def create_amazon_payment_entry(self, company, mode_of_payment, posting_date=None):
        '''
            Create an Amazon Payment Entry (saved as Draft):
                payment_file         <- converted CSV
                payment_file_txtxml  <- original settlement .txt / .xml
            Then clear the files on this document.
            Returns the name of the new document.
        '''
        if not self.converted_file:
            frappe.throw(_("There is no converted file yet. Save the document with a settlement file first."))

        meta = frappe.get_meta(PAYMENT_ENTRY_DOCTYPE)
        for fieldname in (PE_FILE_FIELD, PE_TXT_XML_FIELD, PE_DATE_FIELD, PE_COMPANY_FIELD, PE_MODE_FIELD):
            if not meta.has_field(fieldname):
                frappe.throw(_("Field {0} was not found in {1}. Update the field names at the top of this file.")
                             .format(fieldname, PAYMENT_ENTRY_DOCTYPE))

        copies = {
            PE_FILE_FIELD: copy_file(self.converted_file),
            PE_TXT_XML_FIELD: copy_file(self.settlement_file),
        }

        try:
            payment_entry = frappe.new_doc(PAYMENT_ENTRY_DOCTYPE)
            for fieldname, file_doc in copies.items():
                payment_entry.set(fieldname, file_doc.file_url)
            payment_entry.set(PE_DATE_FIELD, posting_date or today())
            payment_entry.set(PE_COMPANY_FIELD, company)
            payment_entry.set(PE_MODE_FIELD, mode_of_payment)
            payment_entry.insert()
        except Exception:
            for file_doc in copies.values():
                frappe.delete_doc("File", file_doc.name, ignore_permissions=True, force=True)
            raise

        for fieldname, file_doc in copies.items():
            file_doc.db_set({
                "attached_to_doctype": PAYMENT_ENTRY_DOCTYPE,
                "attached_to_name": payment_entry.name,
                "attached_to_field": fieldname,
            })
        self.clear_files()
        return payment_entry.name

    def clear_files(self):
        '''
            Delete the settlement file and converted CSV attached to this document
            and empty both fields.
        '''
        for fieldname in ("settlement_file", "converted_file"):
            file_url = self.get(fieldname)
            if not file_url:
                continue
            file_name = frappe.db.get_value("File", {
                "file_url": file_url,
                "attached_to_doctype": self.doctype,
                "attached_to_name": self.name,
            })
            if file_name:
                frappe.delete_doc("File", file_name, ignore_permissions=True)

        self.db_set({"settlement_file": None, "converted_file": None}, update_modified=False)

def copy_file(file_url):
    '''
        Make a private copy of an existing File and return the new File doc.
    '''
    source = frappe.get_doc("File", {"file_url": file_url})
    content = source.get_content()
    if isinstance(content, str):
        content = content.encode("utf-8")

    return frappe.get_doc({
        "doctype": "File",
        "file_name": source.file_name,
        "is_private": 1,
        "content": content,
    }).insert(ignore_permissions=True)


# ======================================================================
# SETTLEMENT PARSER
# Amazon settlement report (.txt / .xml) -> Amazon "Transactions" CSV
# ======================================================================

COLUMNS = [
    "Date", "Transaction Status", "Transaction type", "Order ID", "Product Details",
    "Total product charges", "Total promotional rebates", "Amazon fees", "Other", "Total (INR)",
]
CHARGE_TYPES = {"principal", "shipping"}

TYPE_LABELS = {
    "order": "Order Payment",
    "refund": "Refund",
    "previous reserve amount balance": "Previous statement's unavailable balance",
    "current reserve amount": "Unavailable balance",
    "amazon easy ship charges": "Amazon Easy Ship Charges",
    "amazon easy ship charges igst": "Amazon Easy Ship Charges",
    "fulfillment fee refund": "Fulfillment Fee Refund",
}
RESERVE_DETAILS = {
    "Previous statement's unavailable balance": "Previous Reserve Amount Balance",
    "Unavailable balance": "Current Reserve Amount",
}
FEE_ONLY_TYPES = {"Amazon Easy Ship Charges", "Fulfillment Fee Refund"}

unknown_seen = Counter()

def D(value):
    """Parse an amount like '-4,841.54' safely."""
    if value is None:
        return Decimal("0")
    s = str(value).strip().replace(",", "")
    return Decimal(s) if s else Decimal("0")

def money(x):
    return f"{x.quantize(Decimal('0.01')):.2f}"

def parse_dt(s):
    if not s:
        return None
    return datetime.fromisoformat(s.strip().replace("Z", "+00:00"))

class Bucket:
    """One output row."""
    def __init__(self, ttype, order_id, sku, dt):
        self.ttype, self.order_id, self.sku, self.dt = ttype, order_id, sku, dt
        self.charges = self.rebates = self.fees = self.other = Decimal("0")

    def add(self, kind, name, amount):
        n = (name or "").strip().lower()
        if kind == "price":
            if n in CHARGE_TYPES:
                self.charges += amount
            else:
                if not any(k in n for k in ("tax", "tcs", "tds")):
                    unknown_seen[("price", name)] += 1
                self.other += amount
        elif kind == "fee":
            self.fees += amount
        elif kind == "promo":
            if "tax" in n:
                self.other += amount
            else:
                if n not in ("shipping", "principal", "promo rebates", "shipping discount"):
                    unknown_seen[("promo", name)] += 1
                self.rebates += amount
        else:
            if self.ttype in FEE_ONLY_TYPES:
                self.fees += amount
            else:
                self.other += amount

    @property
    def total(self):
        return self.charges + self.rebates + self.fees + self.other

class Result:
    def __init__(self):
        self.buckets = OrderedDict()
        self.settlement_id = ""
        self.stated_total = None
        self.skipped_transfers = Decimal("0")
        self.include_transfers = False

    def bucket(self, key, ttype, order_id, sku, dt):
        b = self.buckets.get(key)
        if b is None:
            b = self.buckets[key] = Bucket(ttype, order_id, sku, dt)
        else:
            if not b.sku and sku:
                b.sku = sku
            if dt and (b.dt is None or dt < b.dt):
                b.dt = dt
        return b

def parse_txt(path, res):
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f, delimiter="\t")
        for row in reader:
            g = lambda k: (row.get(k) or "").strip()
            if g("total-amount") and not g("transaction-type"):
                res.settlement_id = g("settlement-id")
                res.stated_total = D(g("total-amount"))
                continue
            raw_type = g("transaction-type")
            if not raw_type:
                continue
            dt = parse_dt(g("posted-date"))

            if raw_type.lower().startswith("transfer of funds"):
                amt = D(g("other-amount"))
                if res.include_transfers:
                    b = res.bucket(("transfer", g("posted-date")), "Transfer of funds unsuccessful",
                                   "---", "Transfer of funds unsuccessful", dt)
                    b.other += amt
                else:
                    res.skipped_transfers += amt
                continue

            ttype = TYPE_LABELS.get(raw_type.lower(), raw_type)
            order_id = g("order-id") or "---"
            sku = g("sku")
            item = g("order-item-code")
            adj = g("merchant-adjustment-item-id") or g("adjustment-id")
            if ttype in RESERVE_DETAILS:
                key = (ttype, g("posted-date"))
                sku = RESERVE_DETAILS[ttype]
            elif ttype in ("Order Payment", "Refund"):
                key = (ttype, order_id, item, adj)
            else:
                key = (ttype, order_id, g("shipment-id"), g("posted-date"))
            b = res.bucket(key, ttype, order_id, sku, dt)

            if g("price-amount"):
                b.add("price", g("price-type"), D(g("price-amount")))
            if g("item-related-fee-amount"):
                b.add("fee", g("item-related-fee-type"), D(g("item-related-fee-amount")))
            for col in ("misc-fee-amount", "other-fee-amount", "shipment-fee-amount", "order-fee-amount"):
                if g(col):
                    b.add("fee", col, D(g(col)))
            if g("promotion-amount"):
                b.add("promo", g("promotion-type"), D(g("promotion-amount")))
            if g("other-amount"):
                b.add("misc", g("item-related-fee-type"), D(g("other-amount")))
            if g("direct-payment-amount"):
                b.add("misc", g("direct-payment-type"), D(g("direct-payment-amount")))

def parse_xml(path, res):
    root = ET.parse(path).getroot()
    sr = root.find(".//SettlementReport")
    if sr is None:
        raise ValueError("No <SettlementReport> found - is this an Amazon settlement XML?")
    sd = sr.find("SettlementData")
    if sd is not None:
        res.settlement_id = sd.findtext("AmazonSettlementID") or ""
        res.stated_total = D(sd.findtext("TotalAmount"))

    def amounts(parent, container, child, kind):
        out = []
        node = parent.find(container)
        if node is not None:
            for c in node.findall(child):
                out.append((kind, c.findtext("Type"), D(c.findtext("Amount"))))
        return out

    for order in sr.findall("Order"):
        oid = order.findtext("AmazonOrderID") or "---"
        for ful in order.findall("Fulfillment"):
            dt = parse_dt(ful.findtext("PostedDate"))
            for item in ful.findall("Item"):
                key = ("Order Payment", oid, item.findtext("AmazonOrderItemCode"), "")
                b = res.bucket(key, "Order Payment", oid, item.findtext("SKU") or "", dt)
                for kind, name, amt in (amounts(item, "ItemPrice", "Component", "price")
                                        + amounts(item, "ItemFees", "Fee", "fee")):
                    b.add(kind, name, amt)
                for p in item.findall("Promotion"):
                    b.add("promo", p.findtext("Type"), D(p.findtext("Amount")))

    for ref in sr.findall("Refund"):
        oid = ref.findtext("AmazonOrderID") or "---"
        for ful in ref.findall("Fulfillment"):
            dt = parse_dt(ful.findtext("PostedDate"))
            for item in ful.findall("AdjustedItem"):
                key = ("Refund", oid, item.findtext("AmazonOrderItemCode"),
                       item.findtext("MerchantAdjustmentItemID") or ref.findtext("AdjustmentID"))
                b = res.bucket(key, "Refund", oid, item.findtext("SKU") or "", dt)
                for kind, name, amt in (amounts(item, "ItemPriceAdjustments", "Component", "price")
                                        + amounts(item, "ItemFeeAdjustments", "Fee", "fee")):
                    b.add(kind, name, amt)
                for p in item.findall("PromotionAdjustment"):
                    b.add("promo", p.findtext("Type"), D(p.findtext("Amount")))

    for ot in sr.findall("OtherTransaction"):
        raw_type = (ot.findtext("TransactionType") or "").strip()
        ttype = TYPE_LABELS.get(raw_type.lower(), raw_type)
        oid = ot.findtext("AmazonOrderID") or "---"
        posted = ot.findtext("PostedDate") or ""
        dt = parse_dt(posted)
        if ttype in RESERVE_DETAILS:
            key, sku = (ttype, posted), RESERVE_DETAILS[ttype]
        elif oid != "---":
            key, sku = (ttype, oid, ot.findtext("ShipmentID") or "", posted), ""
        else:
            key, sku = (ttype, posted), raw_type
        b = res.bucket(key, ttype, oid, sku, dt)
        fees = ot.findall("Fees/Fee")
        if fees:
            for fee in fees:
                b.add("fee", fee.findtext("Type"), D(fee.findtext("Amount")))
        else:
            for a in ot.findall("Amount"):
                b.add("misc", raw_type, D(a.text))
            for a in ot.findall("Charge/Amount"):
                b.add("misc", raw_type, D(a.text))
        # Fee reversals and their tax come as <Fee><Amount> and <Tax><Amount>
        for a in ot.findall("Fee/Amount") + ot.findall("Tax/Amount"):
            b.add("fee", raw_type, D(a.text))

def detect_and_parse(path, res):
    ext = os.path.splitext(path)[1].lower()
    with open(path, "rb") as f:
        head = f.read(200).lstrip()
    if ext == ".xml" or head.startswith(b"<?xml") or head.startswith(b"<Amazon"):
        parse_xml(path, res)
    else:
        parse_txt(path, res)

def fmt_date(dt, tz):
    if dt is None:
        return ""
    d = dt.astimezone(tz)
    return f"{d.day}/{d.month}/{d.year}"

def write_rows(results, out_path, tz, sku_map):
    rows = []
    for res in results:
        for b in res.buckets.values():
            rows.append((b.dt or datetime.min.replace(tzinfo=timezone.utc), b))
    rows.sort(key=lambda x: x[0], reverse=True)

    with open(out_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(COLUMNS)
        for row_dt, b in rows:
            product = sku_map.get(b.sku, b.sku)
            if not product and b.ttype == "Amazon Easy Ship Charges":
                product = "Billing"
            elif not product and b.ttype == "Fulfillment Fee Refund":
                product = "Fulfillment Fee Refund"
            w.writerow([
                fmt_date(b.dt, tz), "Released", b.ttype, b.order_id, product,
                money(b.charges), money(b.rebates), money(b.fees), money(b.other), money(b.total),
            ])
    return len(rows)

def convert_file(path, include_transfers=False, tz_offset=5.5, sku_resolver=None):
    """
    Convert a settlement file to the Transactions CSV text.

    sku_resolver : optional callable(list_of_skus) -> {sku: product name}
    returns      : (csv_text, summary_dict)
    """
    unknown_seen.clear()
    res = Result()
    res.include_transfers = include_transfers
    detect_and_parse(path, res)

    sku_map = {}
    if sku_resolver:
        skus = sorted({b.sku for b in res.buckets.values() if b.sku})
        sku_map = sku_resolver(skus) or {}

    tz = timezone(timedelta(hours=float(tz_offset)))
    with tempfile.TemporaryDirectory() as folder:
        out = os.path.join(folder, "converted.csv")
        rows = write_rows([res], out, tz, sku_map)
        with open(out, encoding="utf-8") as f:
            csv_text = f.read()

    calc = sum((b.total for b in res.buckets.values()), Decimal("0"))
    expected = None
    if res.stated_total is not None:
        expected = res.stated_total - res.skipped_transfers
    matches = expected is not None and abs(calc - expected) < Decimal("0.05")

    return csv_text, {
        "settlement_id": res.settlement_id,
        "rows": rows,
        "sum_of_rows": money(calc),
        "amazon_total": money(res.stated_total) if res.stated_total is not None else None,
        "skipped_transfer": money(res.skipped_transfers),
        "matches": matches,
        "unknown_components": sorted({f"{k}: {n}" for (k, n) in unknown_seen}),
    }