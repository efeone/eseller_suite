// Copyright (c) 2026, efeone and contributors
// For license information, please see license.txt

frappe.ui.form.on("Amazon Settlement Converter", {
	refresh(frm) {
		if (frm.is_new() || !frm.doc.converted_file) {
			return;
		}

		frm.add_custom_button(__("Create Amazon Payment Entry"), () => {
			Promise.all([
				frappe.db.get_single_value("eSeller Settings", "main_company"),
				frappe.db.get_single_value("eSeller Settings", "default_mode_of_payment"),
			]).then(([company, mode]) => {
				frappe.prompt(
					[
						{
							fieldname: "company",
							label: __("Company"),
							fieldtype: "Link",
							options: "Company",
							reqd: 1,
							default: company,
						},
						{
							fieldname: "mode_of_payment",
							label: __("Mode of Payment"),
							fieldtype: "Link",
							options: "Mode of Payment",
							reqd: 1,
							default: mode,
						},
						{
							fieldname: "posting_date",
							label: __("Posting Date"),
							fieldtype: "Date",
							reqd: 1,
							default: frappe.datetime.get_today(),
						},
					],
					(values) => {
						frm
							.call({
								doc: frm.doc,
								method: "create_amazon_payment_entry",
								args: values,
								freeze: true,
								freeze_message: __("Creating Amazon Payment Entry..."),
							})
							.then((r) => {
								if (r.message) {
									frappe.model.clear_doc(frm.doctype, frm.docname);
									frappe.set_route("Form", "Amazon Payment Entry", r.message);
								}
							});
					},
					__("Create Amazon Payment Entry"),
					__("Create")
				);
			});
		});
		frm.change_custom_button_type(__("Create Amazon Payment Entry"), null, "primary");
	},
});