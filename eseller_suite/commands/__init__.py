import click

from frappe.commands import pass_context
from frappe.exceptions import SiteNotSpecifiedError


@click.command("reconcile-amazon-payments")
@click.option("--dry-run", is_flag=True, help="Report what would change without writing.")
@click.argument("names", nargs=-1)
@pass_context
def reconcile_amazon_payments(context, dry_run, names):
	"""Reconcile Amazon Payment Entry rows against invoices already in the database.

	Runs the local invoice-details pass only. It makes no Amazon API call and
	creates, submits or cancels no Sales Order, Sales Invoice or Journal Entry.

	Most rows reported as "missing orders" already have a matching submitted
	Sales Invoice -- the document was simply never re-read after the background
	job submitted it. This clears those without going near Amazon.
	"""
	import frappe

	for site in context.sites:
		try:
			frappe.init(site=site)
			frappe.connect()
			_reconcile_site(site, dry_run, list(names))
		finally:
			frappe.destroy()

	if not context.sites:
		raise SiteNotSpecifiedError


def _reconcile_site(site, dry_run, names):
	from eseller_suite.eseller_suite.doctype.amazon_payment_entry.amazon_payment_entry import (
		report_backlog,
	)

	click.echo(f"\n=== {site} ===")
	if dry_run:
		click.echo("Dry run -- nothing will be written.\n")

	rows = report_backlog(names=names, dry_run=dry_run)

	if not rows:
		click.echo("No draft Amazon Payment Entry documents with pending rows.")
		return

	resolved = 0
	for row in rows:
		resolved += row["resolved"]
		line = (
			f"  {row['name']:<20} pending {row['pending_before']:>5} -> "
			f"{row['pending_after']:>5}   resolved {row['resolved']:>5}"
		)
		if row.get("error"):
			line += f"   ERROR: {row['error']}"
		click.echo(line)

	verb = "would resolve" if dry_run else "resolved"
	click.echo(f"\n{len(rows)} document(s): {verb} {resolved} row(s).")

	if dry_run:
		click.echo("\nRe-run without --dry-run to apply.")


commands = [reconcile_amazon_payments]

#Usage Instructions:
# bench --site wingsunlimited.m.frappe.cloud reconcile-amazon-payments --dry-run
# bench --site wingsunlimited.m.frappe.cloud reconcile-amazon-payments
# bench --site wingsunlimited.m.frappe.cloud reconcile-amazon-payments AMZN-PAY-00084 AMZN-PAY-00152

# --dry-run rolls back instead of committing, so you see the numbers first