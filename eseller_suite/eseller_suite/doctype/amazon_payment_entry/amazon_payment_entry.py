# Copyright (c) 2024, efeone and contributors
# For license information, please see license.txt

import csv
import os
from datetime import datetime

import frappe
from frappe import _
from charset_normalizer import from_path
from frappe.model.document import Document
from frappe.utils import get_url_to_form, flt
from frappe.core.doctype.submission_queue.submission_queue import queue_submission

from eseller_suite.eseller_suite.utils import is_old_data

# A sync pass that fails to shrink the pending set will not shrink it next time
# either, so the loop stops on its own. The cap is a backstop, not the exit.
MAX_SYNC_PASSES = 5

# Status Reason codes. RECONCILE is the only one the operator can clear from
# this form, and it is what gates the Reconcile Invoices button.
RECONCILE = 'reconcile'
BLOCKED = 'blocked'
WAITING = 'waiting'

# Transaction types _process_primary_transaction, _apply_expense_account_rules
# or _process_cancellation can act on. Anything else needs a human.
HANDLED_TRANSACTION_TYPES = {
	'Order Payment',
	'Amazon Easy Ship Charges',
	'Fulfillment Fee Refund',
	'Refund',
	'Other',
	'Unavailable balance',
	"Previous statement's unavailable balance",
	'Service Fees',
	'Inventory Reimbursement',
	'Cancellation',
}
SYNC_JOB_TIMEOUT = 18000

# Fixed set of every account_field your _apply_expense_account_rules / _process_cancellation
# code can ask for. Prefetched once regardless of which rows actually need them --
# it's one cheap query either way.
ALL_ACCOUNT_FIELDS = [
	'inventory_reimbursement_account',
	'inventory_reimbursement_income_account',
	'other_expenses_account',
	'other_income_account',
	'shipping_charges_account',
	'reimbursement_income_account',
	'tds_reimbursement_account',
	'fba_flex_weight_account',
	'order_cancellation_account',
]


class AmazonPaymentEntry(Document):
	def before_save(self):
		'''
		Method to drop links to cancelled Sales Invoices from the payment details
		table.

		The row keeps Ready to Process: like Ignore Transaction, a cancelled
		invoice removes the LINK, not the posting. Amazon still moved the money
		in that payment cycle, so the amount still belongs on the Journal Entry,
		carried by the customer and the default receivable account.

		The one case that genuinely fails is a row left with neither a party nor
		an expense account, which trips "Please re-fetch due to missing account
		or party" at submit. That is flagged, not silently stood down.
		'''
		cancelled = self._cancelled_invoice_links()
		for row in self.payment_details:
			if row.return_sales_invoice in cancelled:
				row.return_sales_invoice = ''
			if row.sales_invoice in cancelled:
				row.sales_invoice = ''

			if self._will_fail_journal_entry(row):
				row.status_reason = _(
					'No party and no expense account. This row will block submission '
					'until invoice details are re-fetched.'
				)
			elif row.status_reason and row.ready_to_process:
				row.status_reason = ''

	@staticmethod
	def _will_fail_journal_entry(row):
		'''The exact shape create_journal_entry throws on.'''
		if not row.ready_to_process or not flt(row.total):
			return False
		if row.transaction_type in [
			'Amazon Easy Ship Charges',
			'Fulfillment Fee Refund',
			'Unavailable balance',
			"Previous statement's unavailable balance",
		]:
			return False
		return not row.customer and not row.amazon_expense_account and not row.sales_invoice

	def _cancelled_invoice_links(self):
		'''Names of the Sales Invoices referenced by this doc that are cancelled.'''
		linked = {
			name
			for row in self.payment_details
			for name in (row.sales_invoice, row.return_sales_invoice)
			if name
		}
		if not linked:
			return set()

		return set(frappe.db.get_all(
			'Sales Invoice',
			filters={'name': ['in', list(linked)], 'docstatus': 2},
			pluck='name',
		))
	 
	def validate(self):
		if not self.payment_details:
			self.process_payment_data()

	def submit(self):
		if len(self.payment_details) > 50:
			queue_submission(self, "_submit")
		else:
			return self._submit()

	def on_submit(self):
		self.validate_missing_invoices()
		frappe.db.set_value(self.doctype, self.name, 'in_progress', 1)
		self.create_journal_entry()

	def process_payment_data(self):
		if self.payment_file:
			attached_file = frappe.get_doc("File", {"file_url": self.payment_file})
			file_path = frappe.get_site_path("private", "files", attached_file.file_name)
			frappe.logger().debug(f"Processing file at path: {file_path}")
			if not os.path.exists(file_path):
				frappe.throw(f"File not found at path: {file_path}")
			if attached_file.file_url.endswith(".csv"):
				self.process_csv(file_path)
			else:
				frappe.throw("Unsupported file format. Only CSV files are supported.")
		else:
			self.payment_details = []

	def process_csv(self, file_path):
		try:
			detected = from_path(file_path).best()
			encoding = detected.encoding

			with open(file_path, "r", encoding=encoding) as file:
				csv_reader = csv.DictReader(file)
				for row in csv_reader:
					self.save_payment_details(row)
		except Exception as e:
			frappe.throw("Error Processing the file: {0}".format(e))

	def parse_date(self, date_str):
		try:
			parsed_date = datetime.strptime(date_str, "%d/%m/%Y").strftime("%Y-%m-%d")
			return parsed_date
		except ValueError:
			frappe.throw(f"Invalid date format: {date_str}")

	def save_payment_details(self, row):
		key_mapping = {
		'Transaction type': "transaction_type",
		'Product Details': "product_details",
		'Order ID': "order_id",
		'Total (INR)': "total"
		}
		if row.get('\ufeff"Date"'):
			key_mapping['\ufeff"Date"'] = "date"
		else:
			key_mapping['Date'] = "date"
		payment_detail = {}
		is_blank_row = True
		for csv_key, internal_key in key_mapping.items():
			value = row.get(csv_key)
			if value:
				is_blank_row = False
				if internal_key == "date":
					value = self.parse_date(value)
				payment_detail[internal_key] = value
		if not is_blank_row and payment_detail.get('transaction_type'):
			self.append("payment_details", payment_detail)

	@frappe.whitelist()
	def fetch_invoice_details(self):
		'''
			Method to get fetch Invoice and Customer details against each Amazon Order IDs
		'''
		has_changes = False

		order_ids = list({
			row.order_id for row in self.payment_details
			if row.order_id and row.order_id != '---'
		})
		service_type_names = list({
			row.product_details for row in self.payment_details
			if row.transaction_type == 'Service Fees' and row.product_details
		})

		# --- one round trip per data source, instead of one per row ---
		so_map = self._prefetch_sales_orders(order_ids)
		invoice_map = prefetch_invoice_details(order_ids, is_return=0)
		return_invoice_map = prefetch_invoice_details(order_ids, is_return=1)
		replaced_jv_map = prefetch_replaced_jvs(order_ids)
		service_type_map = prefetch_service_types(service_type_names)
		account_map, valid_account_fields = prefetch_payment_accounts(ALL_ACCOUNT_FIELDS)

		# Counted once up front so the client's "progress == total" reload test
		# has a stable target. Rows that get ignored mid-loop would otherwise
		# move the goalposts, which is why the old progress bar never settled.
		pending_total = self._pending_row_count()
		processed = 0
		for row in self.payment_details:
			if self._sync_sales_order_flag(row, so_map):
				has_changes = True

			if self._ignore_zero_total(row):
				has_changes = True

			# Ignore Transaction suppresses the Sales Invoice / Journal Entry
			# LINK, not the posting: Amazon already moved the money in this
			# payment cycle, so the amount still belongs on the JV. Only
			# zero-value rows drop out, via the total check below.
			if row.ready_to_process or not flt(row.total):
				continue

			processed += 1
			self._publish_progress('fetch_invoice_details', processed, pending_total)
			row.company = self.company

			if self._process_primary_transaction(row, invoice_map, return_invoice_map, service_type_map):
				has_changes = True
			if self._process_order_payment_reversal(row, replaced_jv_map):
				has_changes = True
			if self._apply_expense_account_rules(row, account_map, valid_account_fields):
				has_changes = True
			if self._process_cancellation(row, account_map, valid_account_fields):
				has_changes = True

			if row.amazon_expense_account:
				row.company = frappe.db.get_value('Account', row.amazon_expense_account, 'company')

			if self._fallback_ready_to_process(row):
				has_changes = True

		if has_changes:
			self.save()

		# Always close the progress bar, even when fewer rows were processed than
		# predicted, so the client reliably reloads.
		self._publish_progress('fetch_invoice_details', pending_total, pending_total)

		return 1

	def _pending_row_count(self):
		'''Rows the fetch_invoice_details loop will actually visit.'''
		return sum(1 for row in self.payment_details if self._is_processable(row))

	@staticmethod
	def _is_processable(row):
		'''Mirrors the loop's own skip condition, so progress totals line up.

		Deliberately wider than pending_rows(): an ignored row is still resolved
		here so it can reach the Journal Entry with an account and an amount.
		'''
		return not row.ready_to_process and flt(row.total)

	def pending_rows(self):
		'''Rows counted as "missing orders" -- same rule as validate_missing_invoices.'''
		return [
			row for row in self.payment_details
			if not row.ready_to_process and not row.ignore_transaction
		]

	def _publish_progress(self, event, progress, total):
		frappe.publish_realtime(
			event,
			dict(progress=progress, total=total),
			doctype=self.doctype,
			docname=self.name,
		)

	def _prefetch_sales_orders(self, order_ids):
		if not order_ids:
			return {}
		rows = frappe.db.get_all(
			'Sales Order',
			filters={'amazon_order_id': ['in', order_ids], 'docstatus': ['!=', 2]},
			fields=['amazon_order_id', 'transaction_date']
		)
		return {r.amazon_order_id: r.transaction_date for r in rows}

	def _sync_sales_order_flag(self, row, so_map):
		'''Mark row as having a Sales Order and flag old transactions to be ignored'''
		if row.order_id and not row.has_sales_order and row.order_id in so_map:
			row.has_sales_order = 1
			if is_old_data(so_map[row.order_id]):
				row.ignore_transaction = 1
			return True
		return False

	def _ignore_zero_total(self, row):
		'''A zero-value transaction has nothing to post -- ignore it instead of processing'''
		if flt(row.total) or row.ignore_transaction:
			return False
		row.ignore_transaction = 1
		row.ready_to_process = 0
		return True

	def _process_primary_transaction(self, row, invoice_map, return_invoice_map, service_type_map):
		'''Mutually exclusive: invoice-linked transactions, unavailable balance, or service fees'''
		if row.order_id and row.transaction_type in [
			'Order Payment', 'Amazon Easy Ship Charges', 'Fulfillment Fee Refund', 'Refund', 'Other'
		]:
			return self._process_invoice_details(row, invoice_map, return_invoice_map)
		elif row.transaction_type in ["Unavailable balance", "Previous statement's unavailable balance"]:
			row.ready_to_process = 1
			return True
		elif row.transaction_type == 'Service Fees':
			return self._process_service_fees(row, service_type_map)
		return False

	def _process_invoice_details(self, row, invoice_map, return_invoice_map):
		'''Resolve Sales Invoice / Customer / return details for order-linked transactions -- pure in-memory now'''
		has_changes = False
		is_return = (
			row.transaction_type in ['Fulfillment Fee Refund', 'Refund']
			or row.product_details == 'Weight Handling Fees Reversal'
		)

		invoice_details = resolve_invoice_from_candidates(invoice_map.get(row.order_id, []), row.total)
		return_invoice_details = (
			resolve_invoice_from_candidates(return_invoice_map.get(row.order_id, []), row.total)
			if is_return else None
		)

		if invoice_details.get('sales_invoice'):
			row.sales_invoice = invoice_details.get('sales_invoice')
			row.company = invoice_details.get('company')
		if invoice_details.get('customer'):
			row.customer = invoice_details.get('customer')
			if not is_return:
				row.ready_to_process = 1
			has_changes = True

		if return_invoice_details:
			if return_invoice_details.get('sales_invoice'):
				row.return_sales_invoice = return_invoice_details.get('sales_invoice')
				row.ready_to_process = 1
				has_changes = True
			if return_invoice_details.get('customer') and not row.customer:
				row.customer = return_invoice_details.get('customer')
				has_changes = True
			if return_invoice_details.get('company'):
				row.company = return_invoice_details.get('company')
				has_changes = True
			if return_invoice_details.get('debit_to'):
				row.default_receivable_account = return_invoice_details.get('debit_to')
				has_changes = True
		elif self.remaining_refunds_have_no_returns:
			row.ready_to_process = 1
			has_changes = True

		return has_changes

	def _process_service_fees(self, row, service_type_map):
		if not row.product_details:
			return False
		expense_account = service_type_map.get(row.product_details)
		if expense_account is None and row.product_details not in service_type_map:
			return False  # Amazon Service Type doesn't exist at all
		has_changes = False
		if row.product_details in service_type_map and row.amazon_service_type != row.product_details:
			row.amazon_service_type = row.product_details
			has_changes = True
		if expense_account:
			row.amazon_expense_account = expense_account
			row.ready_to_process = 1
			has_changes = True
		return has_changes

	def _process_order_payment_reversal(self, row, replaced_jv_map):
		'''Negative Order Payment rows need a replaced JV or an existing invoice/customer before processing'''
		if not (row.transaction_type == 'Order Payment' and row.total and row.order_id):
			return False
		if float(row.total) >= 0:
			return False

		row.ready_to_process = 0
		replaced_jv = replaced_jv_map.get(row.order_id)
		if replaced_jv:
			row.journal_entry = replaced_jv
			if row.sales_invoice and row.customer:
				row.ready_to_process = 1
				return True
		elif row.sales_invoice and row.customer:
			row.ready_to_process = 1
			return True
		return False

	def _set_expense_account(self, row, account_field, account_map, valid_account_fields):
		'''Shared pattern: dict lookup instead of a query, marks row ready if found'''
		if account_field not in valid_account_fields:
			return False
		acct_row = account_map.get(row.company)
		if not acct_row:
			return False
		account = acct_row.get(account_field)
		if not account:
			return False
		row.ready_to_process = 1
		row.amazon_expense_account = account
		return True

	def _apply_expense_account_rules(self, row, account_map, valid_account_fields):
		has_changes = False
		total = float(row.total) if row.total else 0

		if row.transaction_type in ['Other', 'Inventory Reimbursement'] \
			and row.product_details in ['FBA Inventory Reimbursement', 'FBA Reversed Reimbursement'] \
			and row.order_id == '---':
			account_field = (
				'inventory_reimbursement_account' if total < 0
				else 'inventory_reimbursement_income_account' if total > 0
				else None
			)
			if account_field and self._set_expense_account(row, account_field, account_map, valid_account_fields):
				has_changes = True

		if row.transaction_type == 'Inventory Reimbursement' \
			and row.product_details == 'FBA Inventory Reimbursement' and row.order_id and total > 0:
			if self._set_expense_account(row, 'inventory_reimbursement_income_account', account_map, valid_account_fields):
				has_changes = True

		if row.transaction_type == 'Other' and row.product_details == 'Others' and row.order_id == '---':
			account_field = (
				'other_expenses_account' if total < 0
				else 'other_income_account' if total > 0
				else None
			)
			if account_field and self._set_expense_account(row, account_field, account_map, valid_account_fields):
				has_changes = True

		product_to_account = {
			'Easy Ship Shipping Fee': 'shipping_charges_account',
			'Reimbursement or lost or damaged package': 'reimbursement_income_account',
			'TDS Reimbursements': 'tds_reimbursement_account',
			'FBA Flex Weight Handling Fees': 'fba_flex_weight_account',
		}
		if row.transaction_type == 'Other' and row.product_details in product_to_account:
			if self._set_expense_account(row, product_to_account[row.product_details], account_map, valid_account_fields):
				has_changes = True

		return has_changes

	def _process_cancellation(self, row, account_map, valid_account_fields):
		if not (
			row.transaction_type.strip() == 'Cancellation'
			and row.product_details == 'Order Cancellation Charge'
			and row.total and row.order_id
		):
			return False
		if float(row.total) >= 0:
			return False
		return self._set_expense_account(row, 'order_cancellation_account', account_map, valid_account_fields)

	def _fallback_ready_to_process(self, row):
		if row.transaction_type in ['Amazon Easy Ship Charges', 'Fulfillment Fee Refund'] \
			and not row.ready_to_process and not row.ignore_transaction:
			row.ready_to_process = 1
			return True
		return False

	@frappe.whitelist()
	def create_journal_entry(self):
		'''
		Method to create Journal Entry against payment details table row.
		Creates a separate JV for each company found in payment_details.
		'''
		# Group payment_details rows by company
		company_rows = {}
		for row in self.payment_details:
			if row.ready_to_process and row.company and row.total:
				company = row.get("company")
				if company not in company_rows:
					company_rows[company] = []
				company_rows[company].append(row)

		created_jvs = []
		journal_entry_series = frappe.db.get_single_value("eSeller Settings", "journal_entry_series")
		if company_rows and not journal_entry_series:
			frappe.throw(_("Please set Journal Entry Series in eSeller Settings"))

		for company, rows in company_rows.items():
			jv_doc = frappe.new_doc('Journal Entry')
			jv_doc.voucher_type = 'Journal Entry'
			jv_doc.company = company
			jv_doc.posting_date = self.posting_date
			jv_doc.cheque_date = self.posting_date
			jv_doc.cheque_no = self.name
			jv_doc.title = "{0} - {1}".format(self.name, company)
			jv_doc.naming_series = journal_entry_series

			total_debit = 0
			total_credit = 0

			for row in rows:
				if row.ready_to_process and row.total:
					jv_row = jv_doc.append('accounts')

					if row.transaction_type in ["Previous statement's unavailable balance", "Unavailable balance"]:
						jv_row.account = get_account_based_on_company(company, 'amazon_reserve_fund_account')
						jv_row.user_remark = row.product_details

					if row.order_id:
						jv_row.amazon_order_id = row.order_id

					if row.customer:
						jv_row.party_type = 'Customer'
						jv_row.party = row.customer
						jv_row.account = row.default_receivable_account or self.default_receivable_account

					sales_invoice_ref = False
					if row.sales_invoice:
						sales_invoice_ref = row.sales_invoice
						if frappe.db.get_value('Sales Invoice', sales_invoice_ref, 'debit_to'):
							jv_row.account = frappe.db.get_value('Sales Invoice', sales_invoice_ref, 'debit_to')

					if row.return_sales_invoice:
						sales_invoice_ref = row.return_sales_invoice

					if sales_invoice_ref:
						jv_row.reference_type = 'Sales Invoice'
						outstanding_amount = float(frappe.db.get_value('Sales Invoice', sales_invoice_ref, 'outstanding_amount'))
						if outstanding_amount >= float(row.total):
							jv_row.reference_name = sales_invoice_ref
						else:
							jv_row.user_remark = 'Invoice outstanding_amount = {0}'.format(outstanding_amount)

					if row.journal_entry:
						jv_row.reference_type = ''
						jv_row.reference_name = ''

					if row.amazon_expense_account:
						jv_row.user_remark = row.amazon_service_type if row.amazon_service_type else row.product_details
						jv_row.account = row.amazon_expense_account

					if float(row.total) > 0:
						jv_row.credit = abs(float(row.total))
						jv_row.credit_in_account_currency = abs(float(row.total))
						total_credit += abs(float(row.total))
					else:
						jv_row.debit = abs(float(row.total))
						jv_row.debit_in_account_currency = abs(float(row.total))
						total_debit += abs(float(row.total))

					if row.transaction_type not in ['Amazon Easy Ship Charges', 'Fulfillment Fee Refund']:
						if not jv_row.get("account", None) and not jv_row.get("party", None):
							frappe.throw("Please re-fetch due to missing account or party in row # {0}".format(row.idx))

					# Handling shipping charges seperately
					if row.transaction_type == 'Amazon Easy Ship Charges':
						shiping_charges_account = get_account_based_on_company(company, 'shipping_charges_account')
						if not shiping_charges_account:
							frappe.throw("Please set Amazon Shipping Charges Account for company {0} in eSeller Settings".format(company))
						jv_row.account = shiping_charges_account
						jv_row.user_remark = 'Amazon Easy Ship Charges for Order ID: {0}'.format(row.order_id)

					# Handling fulfilment fee refund seperately
					if row.transaction_type == 'Fulfillment Fee Refund':
						fulfilment_fee_refund_account = get_account_based_on_company(company, 'fulfilment_fee_refund_account')
						if not fulfilment_fee_refund_account:
							frappe.throw("Please set Fulfillment Fee Refund Account for company {0} in eSeller Settings".format(company))
						jv_row.account = fulfilment_fee_refund_account
						jv_row.user_remark = 'Fulfillment Fee Refund for Order ID: {0}'.format(row.order_id)

					if row.transaction_type in ['Amazon Easy Ship Charges', 'Fulfillment Fee Refund']:
						jv_row.reference_type = ''
						jv_row.reference_name = ''
						jv_row.party_type = ''
						jv_row.party = ''

				elif frappe.db.get_single_value("eSeller Settings", "use_reserve_lines_in_amazon_payment_entry"):
					reserve_jv_row = jv_doc.append('accounts')
					reserve_jv_row.user_remark = row.product_details

					if float(row.total) > 0:
						amazon_reserve_income_account = get_account_based_on_company(company, 'amazon_reserve_income_account')
						if not amazon_reserve_income_account:
							frappe.throw("Please set Amazon Reserve Income Account for company {0} in eSeller Settings".format(company))
						reserve_jv_row.account = amazon_reserve_income_account
						reserve_jv_row.credit = abs(float(row.total))
						reserve_jv_row.credit_in_account_currency = abs(float(row.total))
						total_credit += abs(float(row.total))
					else:
						amazon_reserve_expense_account = get_account_based_on_company(company, 'amazon_reserve_expense_account')
						if not amazon_reserve_expense_account:
							frappe.throw("Please set Amazon Reserve Expense Account for company {0} in eSeller Settings".format(company))
						reserve_jv_row.account = amazon_reserve_expense_account
						reserve_jv_row.debit = abs(float(row.total))
						reserve_jv_row.debit_in_account_currency = abs(float(row.total))
						total_debit += abs(float(row.total))

					if row.order_id:
						reserve_jv_row.amazon_order_id = row.order_id
					if row.customer:
						reserve_jv_row.party_type = 'Customer'
						reserve_jv_row.party = row.customer

			# Add balancing payment account row
			difference_amount = total_debit - total_credit
			if difference_amount:
				payment_account = get_account_based_on_company(company, 'mop_account')
				if not payment_account:
					# Getting default Bank Account
					payment_account = frappe.db.get_value('Company', company, 'default_bank_account')
				if not payment_account:
					# Getting default Cash account
					payment_account = frappe.db.get_value('Company', company, 'default_cash_account')
				if payment_account:
					jv_row = jv_doc.append('accounts')
					jv_row.account = payment_account
					if difference_amount > 0:
						jv_row.credit = difference_amount
						jv_row.credit_in_account_currency = difference_amount
					else:
						jv_row.debit = abs(difference_amount)
						jv_row.debit_in_account_currency = abs(difference_amount)
			if total_debit or total_credit:
				jv_doc.flags.ignore_mandatory = True
				jv_doc.save(ignore_permissions=True)
				jv_doc.submit()
				created_jvs.append(jv_doc)

		# Show success message with links to all created JVs
		links = ", ".join([
			'<a href="{0}">{1}</a>'.format(get_url_to_form(jv.doctype, jv.name), jv.name)
			for jv in created_jvs
		])
		frappe.msgprint(
			'Journal Entries Created: {0}'.format(links),
			alert=True,
			indicator='green'
		)

	@frappe.whitelist()
	def sync_orders(self):
		'''Entry point for Fetch -> Missing Sales Orders.

		Queues the whole workflow as one background job. The old client-side
		loop re-selected the same first N pending rows on every iteration and
		never set an exit condition, so it could run forever against Amazon
		while starving every order below the window.
		'''
		if self.in_progress:
			frappe.throw(
				_('A sync is already running on this document. '
				  'If it has stopped, use Reset Progress and try again.')
			)

		discard_stale_sync_job(self.name)

		# in_progress is set only after enqueue returns, so a refused enqueue
		# (queue full, Redis down) cannot leave the document locked. Both land in
		# the same transaction, and the job itself is registered on commit.
		frappe.enqueue(
			'eseller_suite.eseller_suite.doctype.amazon_payment_entry.amazon_payment_entry.run_order_sync',
			queue='long',
			timeout=SYNC_JOB_TIMEOUT,
			job_id=sync_job_id(self.name),
			deduplicate=True,
			enqueue_after_commit=True,
			payment_entry=self.name,
		)
		frappe.db.set_value(self.doctype, self.name, 'in_progress', 1)
		return 1

	def execute_order_sync(self):
		'''Run the whole order sync in one execution.

		Ordering matters. Invoice details are reconciled from the database
		*first*, because most pending rows turn out to have a matching submitted
		invoice already and need no Amazon traffic at all. Only then are orders
		fetched, and draft invoices are submitted synchronously before the next
		reconciliation pass -- the old flow enqueued the submissions and read the
		invoices immediately afterwards, so it always looked before they existed.
		'''
		repository = get_active_repository()
		summary = {
			'passes': 0,
			'orders_fetched': 0,
			'returns_reprocessed': 0,
			'fetch_errors': {},
			'invoice_errors': {},
			'blocked': {},
		}
		previous_pending = None

		for pass_no in range(1, MAX_SYNC_PASSES + 1):
			# Phase 0 -- local reconciliation. No Amazon calls.
			self.reload()
			self.fetch_invoice_details()
			self.reload()

			pending_count = len(self.pending_rows())
			if not pending_count:
				break

			# Termination guarantee: a pass that does not shrink the pending set
			# will not shrink it next time either.
			if previous_pending is not None and pending_count >= previous_pending:
				break
			previous_pending = pending_count
			summary['passes'] = pass_no

			# Phase 1 -- only orders an Amazon fetch can actually help.
			order_ids, blocked = self._eligible_order_ids()
			summary['blocked'].update(blocked)
			if not order_ids:
				break

			# Phase 3 -- fetch and build the Sales Orders.
			so_before = sales_order_docstatus_map(order_ids)
			payloads, fetch_errors = self._fetch_and_create_orders(repository, order_ids)
			summary['orders_fetched'] += len(payloads)
			summary['fetch_errors'].update(fetch_errors)

			# The targeted replacement for the old second sync.
			summary['returns_reprocessed'] += self._reprocess_returns(
				repository, payloads, so_before
			)

			# Phase 2 -- submit the drafts this pass created, before re-reading.
			summary['invoice_errors'].update(
				submit_draft_amazon_invoices(order_ids)
			)

		# Phase 4 -- record why anything still outstanding is outstanding.
		self.reload()
		self.annotate_pending_rows(summary)
		return summary

	def _eligible_order_ids(self):
		'''(order ids worth fetching, {order id: reason} for the ones that are not).

		An AFN order whose Sales Order is stuck in Draft without fc_location is
		waiting on an AFN Order Shipment Log, which only AFN Order Shipment Entry
		can supply. Fetching it again from Amazon changes nothing, so it is
		excluded rather than retried on every pass.
		'''
		order_ids = {
			row.order_id.strip()
			for row in self.pending_rows()
			if row.order_id and row.order_id.strip() not in ('', '---')
		}
		if not order_ids:
			return [], {}

		blocked = orders_awaiting_afn_log(order_ids)
		return sorted(order_ids - set(blocked)), blocked

	def _fetch_and_create_orders(self, repository, order_ids):
		'''Fetch each order once and build its Sales Order, isolating failures.'''
		payloads, errors = repository.fetch_order_payloads(order_ids)

		total = len(payloads)
		for index, (order_id, payload) in enumerate(payloads.items(), start=1):
			self._publish_progress('amazon_order_sync', index, total)
			try:
				repository.create_sales_order(payload)
				frappe.db.commit()
			except Exception as e:
				# One bad order must not abandon the rest of the batch.
				frappe.db.rollback()
				errors[order_id] = str(e)
				frappe.log_error(
					title=f'Amazon Payment Entry sync failed for order {order_id}',
					message=frappe.get_traceback(),
				)

		return payloads, errors

	def _reprocess_returns(self, repository, payloads, so_before):
		'''Re-enter create_sales_order for orders that just became eligible for returns.

		create_sales_order reads the Sales Order docstatus *before* it creates
		the order, so the return branch is unreachable for an order whose Sales
		Order is created and submitted in the same call. That is the real reason
		the workflow needed a second full sync. Re-entering for just the affected
		orders costs no extra Amazon calls, because the order items and financial
		events are already memoised on this repository.
		'''
		if not payloads:
			return 0

		so_after = sales_order_docstatus_map(list(payloads))
		reprocessed = 0

		for order_id, payload in payloads.items():
			if so_before.get(order_id) == 1 or so_after.get(order_id) != 1:
				continue

			events = repository.list_financial_events(order_id) or {}
			if not (events.get('FinancialEvents') or {}).get('RefundEventList'):
				continue

			try:
				repository.create_sales_order(payload)
				frappe.db.commit()
				reprocessed += 1
			except Exception:
				frappe.db.rollback()
				frappe.log_error(
					title=f'Amazon return reprocessing failed for order {order_id}',
					message=frappe.get_traceback(),
				)

		return reprocessed

	def annotate_pending_rows(self, summary=None):
		'''Write a per-row reason for everything still pending, and clear stale ones.'''
		summary = summary or {}
		reasons = build_pending_reasons(
			self.pending_rows(),
			blocked=summary.get('blocked') or {},
			fetch_errors=summary.get('fetch_errors') or {},
			invoice_errors=summary.get('invoice_errors') or {},
		)

		has_changes = False
		for row in self.payment_details:
			reason, error = reasons.get(row.name, ('', ''))
			if row.status_reason != reason:
				row.status_reason = reason
				has_changes = True
			if row.last_sync_error != error:
				row.last_sync_error = error
				has_changes = True

		if has_changes:
			self.save()

	@frappe.whitelist()
	def submit_invoices_in_background(self):
		'''
			Method to trigger Sales Invoice Submission RQ Job
		'''
		frappe.enqueue("eseller_suite.eseller_suite.doctype.amazon_sp_api_settings.amazon_sp_api_settings.enq_si_submit", queue="long")
		return 1 #for client side to know that the job has been triggered

	@frappe.whitelist()
	def unset_ready_to_process(self):
		'''Method to uncheck ready to process for all the rows in the payment details table'''
		for row in self.payment_details:
			row.ready_to_process = 0
			row.has_sales_order = 0
			row.sales_invoice = ''
			row.return_sales_invoice = ''
			row.journal_entry = ''
			row.company = ''
			row.amazon_expense_account = ''
			row.customer = ''
			row.status_reason = ''
			row.last_sync_error = ''
		self.save()
		return 1

	def validate_missing_invoices(self):
		'''
			Validate whether all rows are processed before submission.
		'''
		remaining_count = sum(
			1 for row in self.payment_details if not (row.ready_to_process or row.ignore_transaction)
		)

		if remaining_count:
			frappe.throw(
				title="Action Required",
				msg=_("{0} row(s) are still pending invoice fetch. Please process all rows before submitting.").format(remaining_count)
			)


def get_active_repository():
	"""The AmazonRepository for the active SP API Settings."""
	from eseller_suite.eseller_suite.doctype.amazon_sp_api_settings.amazon_repository import (
		AmazonRepository,
	)

	setting = frappe.db.get_value('Amazon SP API Settings', {'is_active': 1}, 'name')
	if not setting:
		frappe.throw(_('No active Amazon SP API Settings found.'))

	return AmazonRepository(setting)


def sync_job_id(payment_entry):
	return f'amazon-payment-sync::{payment_entry}'


def discard_stale_sync_job(payment_entry):
	"""Drop an RQ job left behind by a worker that died mid-sync.

	A worker killed outright -- deploy, restart, OOM -- never unwinds its job, so
	RQ keeps it marked STARTED indefinitely. frappe.enqueue(deduplicate=True)
	then silently refuses to queue the replacement and the document can never be
	synced again. in_progress is the real lock and the caller has just cleared
	it, so the corpse goes.
	"""
	from frappe.utils.background_jobs import get_job

	try:
		job = get_job(sync_job_id(payment_entry))
	except Exception:
		# Never block a sync because the queue could not be inspected.
		return

	if not job:
		return

	try:
		job.delete()
	except Exception:
		frappe.log_error(
			title=f'Could not discard stale Amazon sync job for {payment_entry}',
			message=frappe.get_traceback(),
		)


def run_order_sync(payment_entry):
	"""Background entry point. Always clears in_progress, however it ends."""
	doc = frappe.get_doc('Amazon Payment Entry', payment_entry)
	summary = None
	try:
		summary = doc.execute_order_sync()
	except Exception:
		frappe.db.rollback()
		frappe.log_error(
			title=f'Amazon Payment Entry order sync failed: {payment_entry}',
			message=frappe.get_traceback(),
		)
	finally:
		frappe.db.set_value(
			'Amazon Payment Entry', payment_entry, 'in_progress', 0, update_modified=False
		)
		frappe.db.commit()
		frappe.publish_realtime(
			'amazon_order_sync_complete',
			summary or {},
			doctype='Amazon Payment Entry',
			docname=payment_entry,
		)

	return summary


def submit_draft_amazon_invoices(order_ids):
	"""Submit the draft Sales Invoices for these orders, now, not in a queue."""
	from eseller_suite.eseller_suite.doctype.amazon_sp_api_settings.amazon_sp_api_settings import (
		enq_si_submit,
	)

	return enq_si_submit(amazon_order_ids=order_ids) or {}


def sales_order_docstatus_map(order_ids):
	"""{amazon_order_id: highest docstatus seen}, ignoring cancelled orders."""
	if not order_ids:
		return {}

	rows = frappe.db.get_all(
		'Sales Order',
		filters={'amazon_order_id': ['in', list(order_ids)], 'docstatus': ['!=', 2]},
		fields=['amazon_order_id', 'docstatus'],
	)

	result = {}
	for row in rows:
		result[row.amazon_order_id] = max(result.get(row.amazon_order_id, 0), row.docstatus)
	return result


def orders_awaiting_afn_log(order_ids):
	"""{order_id: reason} for AFN orders blocked on an AFN Order Shipment Log.

	validate_amazon_so_submit refuses to submit an AFN Sales Order without
	fc_location, and process_fc_based_changes can only set fc_location from an
	AFN Order Shipment Log. Those logs come from AFN Order Shipment Entry, never
	from the Orders API, so refetching such an order from Amazon is pure waste.
	"""
	if not order_ids:
		return {}

	draft_afn = frappe.db.get_all(
		'Sales Order',
		filters={
			'amazon_order_id': ['in', list(order_ids)],
			'docstatus': 0,
			'fulfillment_channel': 'AFN',
			'fc_location': ['in', ['', None]],
		},
		pluck='amazon_order_id',
	)
	if not draft_afn:
		return {}

	with_logs = set(frappe.db.get_all(
		'AFN Order Shipment Log',
		filters={'amazon_order_id': ['in', draft_afn]},
		pluck='amazon_order_id',
		distinct=True,
	))

	reason = _('Awaiting AFN shipment log. Upload the AFN Order Shipment Entry for this order.')
	return {order_id: reason for order_id in draft_afn if order_id not in with_logs}


def build_pending_reasons(pending_rows, blocked=None, fetch_errors=None, invoice_errors=None):
	"""{row name: (status_reason, last_sync_error)} for every pending row.

	Distinguishes a genuine sync failure from a valid wait, so the operator can
	tell which rows need action and which are simply not theirs to fix.
	"""
	blocked = blocked or {}
	fetch_errors = fetch_errors or {}
	invoice_errors = invoice_errors or {}

	order_ids = [
		row.order_id.strip()
		for row in pending_rows
		if row.order_id and row.order_id.strip() not in ('', '---')
	]
	# Derived here rather than taken only from the caller, so "Sales Order is
	# still in Draft" is never shown when the real, actionable reason is that
	# the order is waiting on an AFN shipment log.
	blocked = {**orders_awaiting_afn_log(set(order_ids)), **blocked}

	so_state = sales_order_docstatus_map(order_ids)
	si_state = _sales_invoice_state(order_ids)
	blocked_invoices = _invoice_errors_by_order(invoice_errors, order_ids)

	reasons = {}
	for row in pending_rows:
		order_id = (row.order_id or '').strip()
		error = fetch_errors.get(order_id, '')

		if not order_id or order_id == '---':
			reason = _('No Amazon order ID on this transaction. Resolve it manually.')
		elif order_id in blocked:
			reason = blocked[order_id]
		elif error:
			reason = _('Amazon fetch failed. See Last Sync Error.')
		else:
			_code, reason = _invoice_state_reason(
				row, order_id, so_state, si_state, blocked_invoices
			)

		reasons[row.name] = (reason, error)

	return reasons


@frappe.whitelist()
def get_reconcilable_order_ids(amazon_payment_entry):
	'''Order IDs the Reconcile Invoices dialog can resolve on this document.

	Deliberately a module function taking a name, not a document method. A
	`frm.call` with a doc payload goes through run_doc_method, which calls
	check_if_latest() and so takes a `SELECT ... FOR UPDATE` on the row. Under
	MariaDB snapshot isolation that read raises ER_CHECKREAD -- reported as
	"Deadlock Occurred" -- whenever a background invoice job is writing the same
	document, which is precisely when the form refreshes and asks for this.
	'''
	frappe.has_permission('Amazon Payment Entry', 'read', amazon_payment_entry, throw=True)
	doc = frappe.get_doc('Amazon Payment Entry', amazon_payment_entry)
	return reconcilable_order_ids(doc.pending_rows())


def reconcilable_order_ids(pending_rows):
	'''Order IDs the Reconcile Invoices dialog can actually resolve.

	Derived from the same classifier that writes Status Reason, so the button
	appears exactly when a row tells the operator to use it.
	'''
	order_ids = [
		row.order_id.strip()
		for row in pending_rows
		if row.order_id and row.order_id.strip() not in ('', '---')
	]
	if not order_ids:
		return []

	blocked = orders_awaiting_afn_log(set(order_ids))
	so_state = sales_order_docstatus_map(order_ids)
	si_state = _sales_invoice_state(order_ids)

	reconcilable = set()
	for row in pending_rows:
		order_id = (row.order_id or '').strip()
		if not order_id or order_id == '---' or order_id in blocked:
			continue
		code, _message = _invoice_state_reason(row, order_id, so_state, si_state, {})
		if code == RECONCILE:
			reconcilable.add(order_id)

	return sorted(reconcilable)


def _sales_invoice_state(order_ids):
	"""{order_id: {'submitted': n, 'draft': n, 'returns': n}}"""
	if not order_ids:
		return {}

	rows = frappe.db.get_all(
		'Sales Invoice',
		filters={'amazon_order_id': ['in', list(set(order_ids))], 'docstatus': ['!=', 2]},
		fields=['amazon_order_id', 'docstatus', 'is_return'],
	)

	state = {}
	for row in rows:
		counts = state.setdefault(
			row.amazon_order_id, {'submitted': 0, 'draft': 0, 'returns': 0}
		)
		if row.is_return:
			if row.docstatus == 1:
				counts['returns'] += 1
		elif row.docstatus == 1:
			counts['submitted'] += 1
		else:
			counts['draft'] += 1

	return state


def _invoice_errors_by_order(invoice_errors, order_ids):
	"""Map the per-invoice submission errors back onto their Amazon orders."""
	if not invoice_errors:
		return {}

	rows = frappe.db.get_all(
		'Sales Invoice',
		filters={'name': ['in', list(invoice_errors)]},
		fields=['name', 'amazon_order_id'],
	)
	return {
		row.amazon_order_id: invoice_errors[row.name]
		for row in rows
		if row.amazon_order_id
	}


def _is_return_row(row):
	"""Same test _process_invoice_details uses to decide a row needs a return invoice."""
	return (
		row.transaction_type in ['Fulfillment Fee Refund', 'Refund']
		or row.product_details == 'Weight Handling Fees Reversal'
	)


def _invoice_state_reason(row, order_id, so_state, si_state, blocked_invoices):
	'''(code, message) for one pending row.

	The code is what decides whether Reconcile Invoices is offered, so the
	button and the message can never disagree -- telling an operator to use a
	button that is not on screen is worse than saying nothing.
	'''
	counts = si_state.get(order_id, {'submitted': 0, 'draft': 0, 'returns': 0})
	is_return = _is_return_row(row)

	if counts['submitted'] > 1:
		return RECONCILE, _(
			'{0} submitted invoices for this order. Use Reconcile Invoices.'
		).format(counts['submitted'])

	if counts['draft']:
		blocked = blocked_invoices.get(order_id)
		if blocked:
			return BLOCKED, _('Sales Invoice could not be submitted: {0}').format(blocked)
		return WAITING, _('Sales Invoice is still in Draft.')

	if order_id not in so_state:
		return WAITING, _('No Sales Order exists for this order.')

	if so_state[order_id] == 0:
		return WAITING, _('Sales Order is still in Draft.')

	if not counts['submitted']:
		return WAITING, _('Sales Order is submitted but has no Sales Invoice.')

	if is_return and not counts['returns']:
		return BLOCKED, _(
			'Refund row with no return invoice. Amazon reported no refund for this '
			'order, or the return invoice could not be created.'
		)

	if is_return and counts['returns'] > 1:
		return RECONCILE, _(
			'{0} return invoices for this order. Use Reconcile Invoices.'
		).format(counts['returns'])

	# One submitted invoice, nothing ambiguous about it, yet the row did not
	# resolve. The transaction type itself carries no processing rule, so no
	# amount of reconciling or re-fetching will help.
	if row.transaction_type not in HANDLED_TRANSACTION_TYPES:
		return BLOCKED, _(
			'Transaction type "{0}" has no processing rule. Resolve it manually.'
		).format(row.transaction_type)

	return RECONCILE, _(
		'Invoice found but it could not be matched automatically. Use Reconcile Invoices.'
	)



def report_backlog(names=None, dry_run=True):
	"""Run the local invoice-details pass over draft Payment Entries.

	Makes no Amazon API call: every row it resolves was already resolvable from
	the database, and was only outstanding because the document had not been
	re-read since its invoices were submitted.

	Returns one dict per document describing what changed, or what would have.
	"""
	if names:
		candidates = frappe.db.get_all(
			'Amazon Payment Entry',
			filters={'name': ['in', list(names)]},
			pluck='name',
		)
	else:
		candidates = frappe.db.get_all(
			'Amazon Payment Entry', filters={'docstatus': 0}, pluck='name'
		)

	results = []
	for name in sorted(candidates):
		doc = frappe.get_doc('Amazon Payment Entry', name)
		pending_before = len(doc.pending_rows())
		if not pending_before:
			continue

		result = {
			'name': name,
			'pending_before': pending_before,
			'pending_after': pending_before,
			'resolved': 0,
			'error': '',
		}

		try:
			doc.fetch_invoice_details()
			doc.annotate_pending_rows()
			doc.reload()
			result['pending_after'] = len(doc.pending_rows())
			result['resolved'] = pending_before - result['pending_after']
		except Exception as e:
			frappe.db.rollback()
			result['error'] = str(e)
			frappe.log_error(
				title=f'Backlog reconciliation failed for {name}',
				message=frappe.get_traceback(),
			)
			results.append(result)
			continue

		# Committed per document so one failure cannot undo the others.
		frappe.db.rollback() if dry_run else frappe.db.commit()
		results.append(result)

	return results


def get_invoice_details(amazon_order_id, is_return=0, amount=0):
	'''
		This method will return the Invoice ID and Customer
	'''
	invoice_details = {}
	si = frappe.db.exists('Sales Invoice', {'amazon_order_id':amazon_order_id, 'is_return':is_return, 'docstatus':1})
	si_list = frappe.db.get_all('Sales Invoice', {'amazon_order_id':amazon_order_id, 'is_return':is_return, 'docstatus':1})
	if len(si_list)>1:
		new_si_list = frappe.db.get_all('Sales Invoice', {'amazon_order_id':amazon_order_id, 'is_return':is_return, 'docstatus':1, 'grand_total': amount})
		si = False
		if len(new_si_list)==1:
			si = new_si_list[0].name
	if si:
		customer, company, debit_to = frappe.db.get_value('Sales Invoice', si, ['customer', 'company', 'debit_to'])
		invoice_details['sales_invoice'] = si
		invoice_details['customer'] = customer
		invoice_details['company'] = company
		invoice_details['debit_to'] = debit_to
	return invoice_details

def get_account_based_on_company(company, account_type):
	"""
		Returns the account configured for the given company and account_type
		from Amazon Payment Account, if the field exists.
	"""
	meta = frappe.get_meta("Amazon Payment Account")

	if not meta.has_field(account_type):
		return None

	return frappe.db.get_value(
		"Amazon Payment Account",
		{
			"company": company,
			"parent": "eSeller Settings",
		},
		account_type,
	)

def prefetch_invoice_details(order_ids, is_return=0):
	'''
	Bulk version of get_invoice_details. Fetches ALL matching Sales Invoices in one query,
	grouped by amazon_order_id. Ambiguous cases (multiple SI per order) are resolved
	later, in memory, using each row's own amount -- no extra query needed since
	grand_total is already fetched here.

	Returns: {order_id: [si_row, si_row, ...]}
	'''
	if not order_ids:
		return {}
	si_list = frappe.db.get_all(
		'Sales Invoice',
		filters={'amazon_order_id': ['in', order_ids], 'is_return': is_return, 'docstatus': 1},
		fields=['name', 'amazon_order_id', 'customer', 'company', 'debit_to', 'grand_total']
	)
	grouped = {}
	for si in si_list:
		grouped.setdefault(si.amazon_order_id, []).append(si)
	return grouped


def resolve_invoice_from_candidates(candidates, amount):
	'''
	In-memory equivalent of the old "requery with grand_total filter" branch.
	candidates: list of si rows for one order_id (from prefetch_invoice_details)
	'''
	if not candidates:
		return {}

	si = None
	if len(candidates) == 1:
		si = candidates[0]
	else:
		matches = [r for r in candidates if flt(r.grand_total) == flt(amount)]
		if len(matches) == 1:
			si = matches[0]

	if not si:
		return {}

	return {
		'sales_invoice': si.name,
		'customer': si.customer,
		'company': si.company,
		'debit_to': si.debit_to,
	}


def prefetch_service_types(service_type_names):
	'''Bulk version of get_amazon_service_type_details. Returns {name: expense_account}'''
	if not service_type_names:
		return {}
	rows = frappe.db.get_all(
		'Amazon Service Type',
		filters={'name': ['in', list(service_type_names)]},
		fields=['name', 'expense_account']
	)
	return {r.name: r.expense_account for r in rows}


def prefetch_replaced_jvs(order_ids):
	'''
	Bulk version of get_replaced_jv. Returns {order_id: journal_entry_name}.
	NOTE: original get_value had no order_by, so its "first match" was whatever
	Frappe's default ordering returned (typically modified desc). This preserves
	that by explicitly ordering modified desc and keeping the first hit per group.
	If your intent was actually "any match", this is equivalent or safer.
	'''
	if not order_ids:
		return {}
	rows = frappe.db.get_all(
		'Journal Entry',
		filters={'docstatus': 1, 'amazon_order_id': ['in', order_ids]},
		fields=['name', 'amazon_order_id'],
		order_by='modified desc'
	)
	result = {}
	for r in rows:
		result.setdefault(r.amazon_order_id, r.name)  # first hit per order_id wins (latest, due to ordering)
	return result


def prefetch_payment_accounts(account_types):
	'''
	Bulk version of get_account_based_on_company. Single query for ALL companies
	instead of one query per (company, account_type) pair.
	Returns: (map, valid_fields) where map = {company: {field: value, ...}}
	'''
	meta = frappe.get_meta("Amazon Payment Account")
	valid_fields = [f for f in account_types if meta.has_field(f)]
	if not valid_fields:
		return {}, valid_fields

	rows = frappe.db.get_all(
		'Amazon Payment Account',
		filters={'parent': 'eSeller Settings'},
		fields=['company'] + valid_fields
	)
	return {r.company: r for r in rows}, valid_fields
