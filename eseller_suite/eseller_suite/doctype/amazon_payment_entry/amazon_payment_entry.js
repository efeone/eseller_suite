// Copyright (c) 2024, efeone and contributors
// For license information, please see license.txt

frappe.ui.form.on("Amazon Payment Entry", {
	setup(frm) {
		const original_dirty = frm.dirty;
		frm.dirty = function () {
			original_dirty.apply(frm, arguments);
			// runs whenever form becomes dirty
			on_form_dirty(frm);
		};
	},
	onload(frm) {
		if (frm.is_new()) {
			frappe.db.get_single_value('eSeller Settings', 'default_mode_of_payment').then(default_mode_of_payment => {
				frm.set_value('mode_of_payment', default_mode_of_payment);
			});
		}
		frm.set_df_property('payment_details', 'cannot_add_rows', true)
	},
	refresh(frm) {
		if (frm.doc.in_progress) {
			frm.set_intro('Background syncing is in progress, Please wait and reload again', 'orange');
			frm.disable_form();
			frm.disable_save();
		}
		if (!frm.is_new() && frm.doc.docstatus === 0 && frm.doc.in_progress === 0) {
			handle_custom_buttons(frm);
		}
		if (!frm.is_new() && frm.doc.docstatus === 0) {
			set_introduction_texts(frm);
		}
		handle_realtime_updates(frm);
	},
	reset_progress(frm) {
		frm.set_value('in_progress', 0);
		frm.save_or_update();
		frm.reload_doc();
	}
});

function on_form_dirty(frm) {
	if (frm.doc.docstatus === 0) {
		frm.enable_save();
	}
}

function handle_realtime_updates(frm) {
	frappe.realtime.on("fetch_invoice_details", (data) => {
		frappe.hide_msgprint(true);
		frappe.show_progress('Fetching Invoice Details...', data.progress, data.total, __("Fetching {0} of {1} invoices", [data.progress, data.total]), true);
		if (data.progress === data.total) {
			frm.reload_doc();
		}
	});
	frappe.realtime.on("amazon_order_sync", (data) => {
		frappe.hide_msgprint(true);
		frappe.show_progress('Syncing Sales Orders..', data.progress, data.total, __("Fetching order {0} of {1}", [data.progress, data.total]));
	});
	frappe.realtime.on("amazon_order_sync_complete", (summary) => {
		frappe.hide_progress();
		show_sync_summary(summary);
		frm.reload_doc();
	});
}

function show_sync_summary(summary) {
	const fetch_errors = Object.keys(summary?.fetch_errors || {}).length;
	const invoice_errors = Object.keys(summary?.invoice_errors || {}).length;
	const blocked = Object.keys(summary?.blocked || {}).length;

	let message = __("Fetched {0} order(s) in {1} pass(es).", [
		summary?.orders_fetched || 0,
		summary?.passes || 0,
	]);
	if (blocked) {
		message += " " + __("{0} order(s) are waiting on an AFN shipment log.", [blocked]);
	}
	if (fetch_errors || invoice_errors) {
		message += " " + __("{0} order(s) and {1} invoice(s) failed - see Status Reason on the rows.", [
			fetch_errors,
			invoice_errors,
		]);
	}

	frappe.show_alert(
		{
			message: message,
			indicator: fetch_errors || invoice_errors ? "orange" : "green",
		},
		10
	);
}

function handle_custom_buttons(frm) {
	if (!frm.is_new() && frm.doc.docstatus === 0) {
		frm.add_custom_button('Invoice Details', () => {
			fetch_invoice_details(frm);
		}, 'Fetch');

		frm.add_custom_button('Missing Sales Orders', () => {
			get_missing_sales_orders(frm);
		}, 'Fetch');

		// Button for debug purposes only for System Manager
		if (frappe.user.has_role('System Manager')) {
			frm.add_custom_button('Unset Ready to Process', () => {
				unset_ready_to_process(frm);
			}, 'Fetch');
		}

		get_reconcilable_order_ids(frm).then((order_ids) => {
			if (order_ids.length) {
				frm.add_custom_button(__("Reconcile Invoices"), () => {
					show_payment_reconciliation_dialog(frm, order_ids);
				});
			}
		}).catch(() => {
			// Never let a failed lookup hide the rest of the form's buttons.
		});
	}
}

function fetch_invoice_details(frm) {
	frm.call({
		method: "fetch_invoice_details",
		doc: frm.doc,
		callback: function (r) {
			frappe.show_alert({
				message: __("Invoice Details fetched.."),
				indicator: "green",
			});
			frm.reload_doc();
		},
		freeze: true,
		freeze_message: __('Fetching Invoice Details...')
	});
}

/**
 * Queues the whole order sync as one background job.
 *
 * This used to be a browser-side do/while that re-read the first N pending rows
 * on every iteration and set `has_more_orders = true` unconditionally, so it
 * only ever exited when nothing was pending. Any permanently stuck row made it
 * loop forever against the Amazon API.
 */
function get_missing_sales_orders(frm) {
	frm.call({
		method: "sync_orders",
		doc: frm.doc,
		freeze: true,
		freeze_message: __("Queueing order sync..."),
		callback: () => {
			frappe.show_alert(
				{
					message: __("Order sync started. You can leave this page; progress is shown here."),
					indicator: "blue",
				},
				7
			);
			frm.reload_doc();
		},
	});
}

/**
 * function to uncheck ready to process checks in all the lines in the table
 */
function unset_ready_to_process(frm) {
	frm.call({
		method: "unset_ready_to_process",
		doc: frm.doc,
		freeze: true,
		freeze_message: __("Removing Ready to Process.."),
		callback: (r) => {
			if (r && r.message) {
				frappe.show_alert({
					message: __('Ready to Process removed successfully'),
					indicator: 'green'
				}, 5);
			}
			frm.reload_doc();
		}
	});
}

function set_introduction_texts(frm) {
	if (frm.doc.docstatus === 0) {
		frm.set_intro('');
		const total_count = frm.doc.payment_details ? frm.doc.payment_details.length : 0;
		// Get rows where checkbox is NOT checked
		const remaining_rows = (frm.doc.payment_details || []).filter(
			row => !row.ready_to_process && !row.ignore_transaction
		);
		// Remaining unchecked rows count
		const remaining_count = remaining_rows.length;

		if (remaining_count === 0) {
			frm.set_intro('Amazon Payment Entry is ready to submit', 'green');
		}
		else {
			let intro = __('Please process all missing orders ({0} out of {1} remaining) before submitting.',
				[remaining_count, total_count]);

			let top_reason = get_top_status_reason(remaining_rows);
			if (top_reason) {
				intro += " " + __('Most common reason: {0}', [top_reason]);
			}

			frm.set_intro(intro, 'red');
			frm.disable_save();
		}
	}
}

function get_top_status_reason(rows) {
	let counts = {};
	for (const row of rows) {
		if (row.status_reason) {
			counts[row.status_reason] = (counts[row.status_reason] || 0) + 1;
		}
	}

	let ranked = Object.entries(counts).sort((a, b) => b[1] - a[1]);
	return ranked.length ? `${ranked[0][0]} (${ranked[0][1]})` : "";
}

function show_payment_reconciliation_dialog(frm, order_ids) {
	if (!order_ids || !order_ids.length) {
		frappe.msgprint(__("No payment rows pending reconciliation."));
		return;
	}

	let dialog = new frappe.ui.Dialog({
		title: __("Payment Reconciliation"),
		size: "extra-large",
		fields: [
			{
				fieldname: "amazon_order_id",
				fieldtype: "Autocomplete",
				label: __("Amazon Order ID"),
				options: order_ids.join("\n"),
				default: order_ids[0],
				reqd: 1,
				change() {
					let order_id = dialog.get_value("amazon_order_id");

					if (order_id) {
						render_reconciliation_ui(frm, dialog, order_id);
					}
				}
			},
			{
				fieldname: "reconciliation_html",
				fieldtype: "HTML"
			}
		],
		primary_action_label: __("Reconcile"),
		primary_action() {
			reconcile_selected_rows(frm, dialog);
		}
	});

	dialog.show();
	render_reconciliation_ui(frm, dialog, order_ids[0]);
}

function get_pending_order_ids(frm) {
	return [
		...new Set(
			(frm.doc.payment_details || [])
				.filter(row =>
					cint(row.ready_to_process) === 0 &&
					cint(row.ignore_transaction) === 0 &&
					row.order_id &&
					row.order_id.trim() !== "" &&
					row.order_id.trim() !== "---"
				)
				.map(row => row.order_id.trim())
		)
	];
}

/**
 * Reconciliation is a human decision about WHICH invoice a payment belongs to,
 * so it is only offered for orders that actually have more than one submitted
 * invoice. Offering it for every pending order buried those few among thousands.
 */
/**
 * Ask the server which orders Reconcile Invoices can actually resolve.
 *
 * This used to count submitted invoices in the browser and offer the button
 * only when an order had more than one. That disagreed with the Status Reason
 * the server writes, so rows could say "Use Reconcile Invoices" while the
 * button was nowhere on screen. One classifier, one answer.
 */
async function get_reconcilable_order_ids(frm) {
	// Sends the name, not the doc: a doc payload would lock the row and collide
	// with any background invoice job writing it.
	const order_ids = await frappe.xcall(
		"eseller_suite.eseller_suite.doctype.amazon_payment_entry.amazon_payment_entry.get_reconcilable_order_ids",
		{ amazon_payment_entry: frm.doc.name }
	);
	return order_ids || [];
}

function is_return_row(row) {
	return (
		["Fulfillment Fee Refund", "Refund"].includes(row.transaction_type) ||
		row.product_details === "Weight Handling Fees Reversal"
	);
}

function get_reconciled_invoice_ids(frm) {
	return new Set(
		(frm.doc.payment_details || [])
			.flatMap(row => [row.sales_invoice, row.return_sales_invoice])
			.filter(Boolean)
	);
}

async function render_reconciliation_ui(frm, dialog, amazon_order_id) {
	let wrapper = dialog.fields_dict.reconciliation_html.$wrapper;

	wrapper.html(`
		<div class="text-muted" style="padding: 15px 0;">
			${__("Loading reconciliation data...")}
		</div>
	`);

	/*
		Filter pending Payment Details
		for selected Amazon Order ID
	*/

	let payment_rows = (frm.doc.payment_details || []).filter(row =>
		row.order_id === amazon_order_id &&
		cint(row.ready_to_process) === 0 &&
		cint(row.ignore_transaction) === 0
	);

	/*
		Get Sales Invoices already linked
		in any Payment Detail row
	*/

	let reconciled_invoice_ids = get_reconciled_invoice_ids(frm);

	/*
		Get submitted Sales Invoices
		for selected Amazon Order ID
	*/

	/*
		Both kinds are listed. A refund row is settled by a RETURN invoice and a
		normal row by the original, so filtering to one kind left the dialog
		empty for whichever rows it excluded.
	*/

	let invoices = await frappe.db.get_list(
		"Sales Invoice",
		{
			filters: {
				docstatus: 1,
				amazon_order_id: amazon_order_id
			},
			fields: [
				"name",
				"amazon_order_id",
				"grand_total",
				"company",
				"customer",
				"debit_to",
				"is_return"
			],
			limit: 0
		}
	);

	/*
		Add reconciliation status
		to each invoice
	*/

	invoices = invoices.map(invoice => ({
		...invoice,
		is_reconciled: reconciled_invoice_ids.has(invoice.name)
	}));

	dialog._payment_rows = payment_rows;
	dialog._invoice_rows = invoices;

	let html = `
		<style>
			.reconciliation-container {
				display: grid;
				grid-template-columns: 1fr 1fr;
				gap: 20px;
				margin-top: 15px;
			}
			.reconciliation-panel {
				border: 1px solid var(--border-color);
				border-radius: 8px;
				overflow: hidden;
			}
			.reconciliation-header {
				padding: 12px 15px;
				font-weight: 600;
				font-size: 15px;
				background: var(--subtle-fg);
				border-bottom: 1px solid var(--border-color);
			}
			.reconciliation-table-wrapper {
				max-height: 450px;
				overflow-y: auto;
			}
			.reconciliation-table {
				margin-bottom: 0;
			}
			.reconciliation-table th {
				position: sticky;
				top: 0;
				background: var(--card-bg);
				z-index: 1;
			}
			.reconciled-invoice-row,
			.reconciled-invoice-row td {
				background-color: #d1e7dd !important;
			}
			.reconciliation-footer {
				display: flex;
				justify-content: space-between;
				padding: 12px 15px;
				font-weight: 600;
				border-top: 1px solid var(--border-color);
			}
			.reconciliation-summary {
				margin-top: 20px;
				padding: 15px;
				border: 1px solid var(--border-color);
				border-radius: 8px;
				display: flex;
				justify-content: space-between;
				align-items: center;
			}
			.reconciliation-difference {
				font-size: 16px;
				font-weight: 600;
			}
			@media (max-width: 900px) {
				.reconciliation-container {
					grid-template-columns: 1fr;
				}
			}
		</style>

		<div class="reconciliation-container">
			<!-- Payment Details -->
			<div class="reconciliation-panel">
				<div class="reconciliation-header">
					${__("Payment Details")}
				</div>
				<div class="reconciliation-table-wrapper">
					<table class="table table-bordered reconciliation-table">
						<thead>
							<tr>
								<th style="width: 40px;">
									<input type="checkbox" class="select-all-payments">
								</th>
								<th>
									${__("Sl")}
								</th>
								<th>
									${__("Transaction Type")}
								</th>
								<th class="text-right">
									${__("Amount")}
								</th>
							</tr>
						</thead>
						<tbody>
							${
								payment_rows.length

								? payment_rows.map(
									(row, index) => `
										<tr>
											<td>
												<input type="checkbox" class="payment-checkbox" data-index="${index}">
											</td>
											<td>
												${row.idx || ""}
											</td>
											<td>
												${frappe.utils.escape_html(row.transaction_type || "")}
											</td>
											<td class="text-right">
												${format_currency(flt(row.total))}
											</td>
										</tr>

									`
								).join("")

								: `
									<tr>
										<td colspan="4" class=" text-center text-muted">
											${
												__("No pending payment rows found.")
											}
										</td>
									</tr>
								`
							}
						</tbody>
					</table>
				</div>

				<div class="reconciliation-footer">
					<span>
						${__("Selected Total")}
					</span>
					<span class="payment-selected-total">
						${format_currency(0)}
					</span>
				</div>
			</div>

			<!-- Sales Invoices -->
			<div class="reconciliation-panel">
				<div class="reconciliation-header">
					${__("Sales Invoices")}
				</div>
				<div class="reconciliation-table-wrapper">
					<table class="table table-bordered reconciliation-table">
						<thead>
							<tr>
								<th style="width: 40px;"></th>
								<th>
									${__("Invoice ID")}
								</th>
								<th>
									${__("Type")}
								</th>
								<th class="text-right">
									${__("Amount")}
								</th>
							</tr>
						</thead>
						<tbody>
							${
								invoices.length
								? invoices.map(
									(invoice, index) => `
										<tr
											class="${
												invoice.is_reconciled
													? "reconciled-invoice-row"
													: ""
											}"
										>
											<td>
												<input type="radio" name="selected_invoice" class="invoice-radio" data-index="${index}">
											</td>
											<td>
												<a href="/app/sales-invoice/${invoice.name}" target="_blank">
													${invoice.name}
												</a>
											</td>
											<td>
												${cint(invoice.is_return) ? __("Return") : __("Invoice")}
											</td>
											<td class="text-right">
												${format_currency(flt(invoice.grand_total))}
											</td>
										</tr>
									`
								).join("")

								: `
									<tr>
										<td colspan="4" class="text-center text-muted">
											${__("No submitted Sales Invoices found.")}
										</td>
									</tr>
								`
							}
						</tbody>
					</table>
				</div>

				<div class="reconciliation-footer">
					<span>
						${__("Selected Total")}
					</span>
					<span class="invoice-selected-total">
						${format_currency(0)}
					</span>
				</div>
			</div>
		</div>

		<div class="reconciliation-summary">
			<div>
				${__(
					"Select payment rows and a Sales Invoice to reconcile."
				)}
			</div>
			<div class="reconciliation-difference">
				${__("Difference")}:
				<span class="difference-value">
					${format_currency(0)}
				</span>
			</div>
		</div>
	`;

	wrapper.html(html);
	setup_reconciliation_events(dialog);
	update_reconciliation_totals(dialog);
}

function setup_reconciliation_events(dialog) {
	let wrapper = dialog.fields_dict.reconciliation_html.$wrapper;

	/*
		Select all payment rows
	*/

	wrapper.on("change", ".select-all-payments", function () {
			let checked = $(this).is(":checked");

			wrapper.find(".payment-checkbox").prop("checked", checked);

			update_reconciliation_totals(dialog);
		}
	);


	/*
		Individual Payment Detail selection
	*/

	wrapper.on(
		"change",
		".payment-checkbox",
		function () {

			let total = wrapper
				.find(".payment-checkbox")
				.length;

			let selected = wrapper
				.find(".payment-checkbox:checked")
				.length;

			wrapper
				.find(".select-all-payments")
				.prop(
					"checked",
					total > 0 && total === selected
				);

			update_reconciliation_totals(dialog);
		}
	);


	/*
		Sales Invoice selection
	*/

	wrapper.on(
		"change",
		".invoice-radio",
		function () {
			update_reconciliation_totals(dialog);
		}
	);
}

function update_reconciliation_totals(dialog) {
	let wrapper = dialog.fields_dict.reconciliation_html.$wrapper;
	let payment_total = 0;
	let invoice_total = 0;

	wrapper
		.find(".payment-checkbox:checked")
		.each(function () {

			let index = cint($(this).attr("data-index"));

			let row = dialog._payment_rows[index];
			payment_total += flt(row.total);
		});

	let selected_invoice = wrapper.find(".invoice-radio:checked");

	if (selected_invoice.length) {
		let index = cint(selected_invoice.attr("data-index"));

		let invoice = dialog._invoice_rows[index];

		invoice_total = flt(invoice.grand_total);
	}

	let difference = flt(payment_total - invoice_total, 2);

	wrapper
		.find(".payment-selected-total")
		.text(format_currency(payment_total));

	wrapper
		.find(".invoice-selected-total")
		.text(format_currency(invoice_total));

	wrapper
		.find(".difference-value")
		.text(format_currency(difference));

	dialog._payment_total = payment_total;
	dialog._invoice_total = invoice_total;
	dialog._difference = difference;

	update_reconcile_button_state(dialog, difference);
}

function update_reconcile_button_state(dialog, difference) {
	let wrapper = dialog.fields_dict.reconciliation_html.$wrapper;

	let primary_button = dialog.get_primary_btn();

	let has_payments = wrapper.find(".payment-checkbox:checked").length > 0;

	let has_invoice = wrapper.find(".invoice-radio:checked").length > 0;

	/*
		Reset button style
	*/

	primary_button
		.removeClass("btn-danger")
		.addClass("btn-primary");

	/*
		Disable until both Payment Details
		and Sales Invoice are selected
	*/

	if (!has_payments || !has_invoice) {
		primary_button.prop("disabled", true);
		return;
	}


	/*
		Exact Match

		Enable button and keep default
		black primary button
	*/

	if (difference === 0) {
		primary_button
			.prop("disabled", false)
			.removeClass("btn-danger")
			.addClass("btn-primary");

		return;
	}


	/*
		Any Difference

		Enable button and make it red
	*/

	primary_button
		.prop("disabled", false)
		.removeClass("btn-primary")
		.addClass("btn-danger");
}

function reconcile_selected_rows(frm, dialog) {
	let wrapper = dialog.fields_dict.reconciliation_html.$wrapper;

	let selected_payment_indexes = [];

	wrapper
		.find(".payment-checkbox:checked")
		.each(function () {
			selected_payment_indexes.push(
				cint($(this).attr("data-index"))
			);

		});


	let selected_invoice = wrapper.find(".invoice-radio:checked");

	if (!selected_payment_indexes.length) {
		frappe.msgprint(
			__("Please select at least one Payment Detail.")
		);

		return;
	}


	if (!selected_invoice.length) {
		frappe.msgprint(
			__("Please select a Sales Invoice.")
		);

		return;
	}

	let invoice_index = cint(selected_invoice.attr("data-index"));

	let invoice = dialog._invoice_rows[invoice_index];

	let payment_total = selected_payment_indexes.reduce((total, index) => {
				return total + flt(dialog._payment_rows[index].total);
			},
			0
		);


	let invoice_total = flt(invoice.grand_total);
	let difference = flt(payment_total - invoice_total, 2);

	/*
		Any Non-Zero Difference

		Show warning and ask for confirmation
	*/

	if (difference !== 0) {
		frappe.confirm(
			`
				<strong>
					${__("Warning: Amount Difference")}
				</strong>

				<br><br>

				${__("Payment Total")}:
				<strong>
					${format_currency(payment_total)}
				</strong>

				<br>

				${__("Invoice Total")}:
				<strong>
					${format_currency(invoice_total)}
				</strong>

				<br>

				${__("Difference")}:
				<strong>
					${format_currency(difference)}
				</strong>

				<br><br>

				${__(
					"The payment total and invoice total do not match. Do you want to continue reconciliation?"
				)}
			`,
			() => {
				complete_reconciliation(frm, dialog, selected_payment_indexes, invoice);
			}
		);

		return;
	}

	complete_reconciliation(frm, dialog, selected_payment_indexes, invoice);
}

function complete_reconciliation(frm, dialog, selected_payment_indexes, invoice) {
	/*
		A refund row is settled by a RETURN invoice and a normal row by the
		original. Mixing them would write the invoice into the wrong field and
		reconcile the row against the wrong document, so the kinds must match.
	*/
	let invoice_is_return = cint(invoice.is_return) === 1;
	let mismatched = selected_payment_indexes.filter(
		index => is_return_row(dialog._payment_rows[index]) !== invoice_is_return
	);

	if (mismatched.length) {
		frappe.msgprint({
			title: __("Invoice Type Does Not Match"),
			indicator: "red",
			message: invoice_is_return
				? __(
					"{0} of the selected row(s) are not refunds, so they cannot be settled by a return invoice. Select the original invoice for them instead.",
					[mismatched.length]
				)
				: __(
					"{0} of the selected row(s) are refunds and need a return invoice, not the original. Select a Return from the list instead.",
					[mismatched.length]
				),
		});
		return;
	}

	let invoice_field = invoice_is_return ? "return_sales_invoice" : "sales_invoice";

	selected_payment_indexes.forEach(index => {
		let row = dialog._payment_rows[index];
		frappe.model.set_value(row.doctype, row.name, invoice_field, invoice.name);
		frappe.model.set_value(row.doctype, row.name, "customer", invoice.customer);
		frappe.model.set_value(row.doctype, row.name, "company", invoice.company);
		frappe.model.set_value(row.doctype, row.name, "default_receivable_account", invoice.debit_to);
		frappe.model.set_value(row.doctype, row.name, "status_reason", "");
		frappe.model.set_value(row.doctype, row.name, "ready_to_process", 1);
	});

	frm.dirty();
	frm.refresh_field("payment_details");

	frm.save()
		.then(() => {
			frappe.show_alert({
				message: __(
					"Successfully reconciled {0} payment row(s) with {1}.", [selected_payment_indexes.length, invoice.name]
				),
				indicator: "green"
			});

			return get_reconcilable_order_ids(frm);
		})
		.then((remaining_order_ids) => {
			if (!remaining_order_ids.length) {
				dialog.hide();
				return;
			}

			dialog.fields_dict.amazon_order_id.df.options = remaining_order_ids.join("\n");

			dialog.fields_dict.amazon_order_id.refresh();

			let current_order_id = dialog.get_value("amazon_order_id");

			let next_order_id = remaining_order_ids.includes(current_order_id) ? current_order_id : remaining_order_ids[0];

			dialog.set_value("amazon_order_id", next_order_id);

			render_reconciliation_ui(frm, dialog, next_order_id);
		});
}
