# Copyright (c) 2024, efeone and Contributors
# See license.txt

from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from eseller_suite.eseller_suite.doctype.amazon_payment_entry.amazon_payment_entry import (
	run_order_sync,
	AmazonPaymentEntry,
	build_pending_reasons,
	orders_awaiting_afn_log,
	resolve_invoice_from_candidates,
	sales_order_docstatus_map,
	reconcilable_order_ids,
)


def make_row(**kwargs):
	"""A payment-details row detached from the database, for pure row logic."""
	defaults = {
		'name': frappe.generate_hash(length=10),
		'order_id': '404-0000000-0000000',
		'transaction_type': 'Order Payment',
		'product_details': '',
		'total': 100.0,
		'ready_to_process': 0,
		'ignore_transaction': 0,
		'has_sales_order': 0,
		'sales_invoice': '',
		'return_sales_invoice': '',
		'customer': '',
		'company': '',
		'amazon_expense_account': '',
		'amazon_service_type': '',
		'journal_entry': '',
		'default_receivable_account': '',
		'status_reason': '',
		'last_sync_error': '',
	}
	defaults.update(kwargs)
	return frappe._dict(defaults)


class TestAmazonPaymentEntryRowRules(FrappeTestCase):
	"""Row-level rules that decide what reaches the Journal Entry."""

	def setUp(self):
		self.doc = AmazonPaymentEntry({'doctype': 'Amazon Payment Entry'})

	def test_ignored_row_is_still_resolved_for_the_journal_entry(self):
		"""Ignore Transaction suppresses the invoice LINK, not the posting.

		Amazon already moved the money in that payment cycle, so the amount still
		belongs on the Journal Entry. The row must therefore still have its
		company and expense account resolved.
		"""
		ignored = make_row(ignore_transaction=1, total=250.0)
		self.doc.payment_details = [ignored]

		with patch.object(self.doc, 'save'), patch.object(
			self.doc, '_process_primary_transaction', return_value=False
		) as processed:
			self.doc.fetch_invoice_details()

		processed.assert_called_once()

	def test_zero_total_row_is_ignored_not_processed(self):
		row = make_row(total=0)
		self.doc.payment_details = [row]

		# The doc is detached, so the save it triggers is not what is under test.
		with patch.object(self.doc, 'save'):
			self.doc.fetch_invoice_details()

		self.assertTrue(row.ignore_transaction)
		self.assertFalse(row.ready_to_process)

	def test_progress_total_counts_only_rows_the_loop_visits(self):
		"""Wider than the missing-orders count: ignored rows are still visited."""
		rows = [
			make_row(ready_to_process=1),
			make_row(ignore_transaction=1),
			make_row(total=0),
			make_row(),
		]
		self.doc.payment_details = rows

		self.assertEqual(self.doc._pending_row_count(), 2)

	def test_pending_rows_match_the_submit_guard(self):
		"""pending_rows() is the "missing orders" count, so it must use the same
		rule as validate_missing_invoices -- including zero-total rows."""
		rows = [make_row(ready_to_process=1), make_row(ignore_transaction=1), make_row(total=0)]
		self.doc.payment_details = rows

		self.assertEqual(len(self.doc.pending_rows()), 1)

	def test_service_type_mutation_is_reported(self):
		"""Setting amazon_service_type must flag a change, or it is never saved."""
		row = make_row(transaction_type='Service Fees', product_details='Refund Administration Fee')

		changed = self.doc._process_service_fees(
			row, {'Refund Administration Fee': None}
		)

		self.assertTrue(changed)
		self.assertEqual(row.amazon_service_type, 'Refund Administration Fee')


class TestCancelledInvoiceHandling(FrappeTestCase):
	"""A cancelled invoice removes the LINK, not the posting.

	Amazon settled the amount in that payment cycle, so the row must still reach
	the Journal Entry, carried by the customer and the default receivable
	account. Standing the row down would silently drop settled money.
	"""

	def _save(self, row, cancelled):
		doc = AmazonPaymentEntry({'doctype': 'Amazon Payment Entry'})
		doc.payment_details = [row]
		with patch.object(doc, '_cancelled_invoice_links', return_value=cancelled):
			doc.before_save()
		return row

	def test_cancelled_invoice_link_is_dropped_but_the_row_still_posts(self):
		row = self._save(
			make_row(sales_invoice='SI-CANCELLED', ready_to_process=1, customer='C'),
			{'SI-CANCELLED'},
		)

		self.assertEqual(row.sales_invoice, '')
		self.assertTrue(row.ready_to_process)
		self.assertEqual(row.status_reason, '')

	def test_cancelled_return_invoice_link_is_dropped(self):
		row = self._save(
			make_row(return_sales_invoice='SI-RET', ready_to_process=1, customer='C'),
			{'SI-RET'},
		)

		self.assertEqual(row.return_sales_invoice, '')
		self.assertTrue(row.ready_to_process)

	def test_row_with_no_party_and_no_account_is_flagged(self):
		"""The exact shape create_journal_entry throws on."""
		row = self._save(
			make_row(sales_invoice='SI-CANCELLED', ready_to_process=1), {'SI-CANCELLED'}
		)

		self.assertTrue(row.ready_to_process)
		self.assertIn('block submission', row.status_reason)

	def test_expense_account_row_is_not_flagged(self):
		row = self._save(
			make_row(ready_to_process=1, amazon_expense_account='Amazon Fees - X'), set()
		)

		self.assertEqual(row.status_reason, '')

	def test_easy_ship_row_is_not_flagged(self):
		"""create_journal_entry sets these accounts itself, after the check."""
		row = self._save(
			make_row(ready_to_process=1, transaction_type='Amazon Easy Ship Charges'), set()
		)

		self.assertEqual(row.status_reason, '')


class TestInvoiceResolution(FrappeTestCase):
	def test_single_candidate_resolves(self):
		candidates = [frappe._dict(name='SI-1', customer='C', company='Co', debit_to='D', grand_total=500)]

		self.assertEqual(resolve_invoice_from_candidates(candidates, 100)['sales_invoice'], 'SI-1')

	def test_ambiguous_candidates_resolve_by_amount(self):
		candidates = [
			frappe._dict(name='SI-1', customer='C', company='Co', debit_to='D', grand_total=500),
			frappe._dict(name='SI-2', customer='C', company='Co', debit_to='D', grand_total=250),
		]

		self.assertEqual(resolve_invoice_from_candidates(candidates, 250)['sales_invoice'], 'SI-2')

	def test_ambiguous_candidates_with_no_amount_match_stay_unresolved(self):
		"""Left for Reconcile Invoices rather than guessed at."""
		candidates = [
			frappe._dict(name='SI-1', customer='C', company='Co', debit_to='D', grand_total=500),
			frappe._dict(name='SI-2', customer='C', company='Co', debit_to='D', grand_total=250),
		]

		self.assertEqual(resolve_invoice_from_candidates(candidates, 999), {})


class TestPendingReasons(FrappeTestCase):
	"""Every pending row must carry a reason an operator can act on."""

	def _reason(self, row, so_state=None, si_state=None, blocked=None):
		with patch(
			'eseller_suite.eseller_suite.doctype.amazon_payment_entry.amazon_payment_entry.sales_order_docstatus_map',
			return_value=so_state or {},
		), patch(
			'eseller_suite.eseller_suite.doctype.amazon_payment_entry.amazon_payment_entry._sales_invoice_state',
			return_value=si_state or {},
		), patch(
			'eseller_suite.eseller_suite.doctype.amazon_payment_entry.amazon_payment_entry.orders_awaiting_afn_log',
			return_value=blocked or {},
		):
			return build_pending_reasons([row])[row.name]

	def test_missing_sales_order(self):
		reason, _error = self._reason(make_row(order_id='404-1'))
		self.assertIn('No Sales Order', reason)

	def test_draft_sales_order(self):
		reason, _error = self._reason(make_row(order_id='404-1'), so_state={'404-1': 0})
		self.assertIn('Draft', reason)

	def test_afn_block_beats_draft_sales_order(self):
		"""The actionable reason is the missing shipment log, not the draft SO."""
		reason, _error = self._reason(
			make_row(order_id='404-1'),
			so_state={'404-1': 0},
			blocked={'404-1': 'Awaiting AFN shipment log.'},
		)
		self.assertIn('AFN shipment log', reason)

	def test_multiple_invoices_point_at_reconciliation(self):
		reason, _error = self._reason(
			make_row(order_id='404-1'),
			so_state={'404-1': 1},
			si_state={'404-1': {'submitted': 2, 'draft': 0, 'returns': 0}},
		)
		self.assertIn('Reconcile Invoices', reason)

	def test_refund_row_without_return_invoice(self):
		reason, _error = self._reason(
			make_row(order_id='404-1', transaction_type='Refund'),
			so_state={'404-1': 1},
			si_state={'404-1': {'submitted': 1, 'draft': 0, 'returns': 0}},
		)
		self.assertIn('return invoice', reason)

	def test_row_without_an_order_id(self):
		reason, _error = self._reason(make_row(order_id='---'))
		self.assertIn('No Amazon order ID', reason)

	def test_fetch_error_is_surfaced_separately(self):
		row = make_row(order_id='404-1')
		with patch(
			'eseller_suite.eseller_suite.doctype.amazon_payment_entry.amazon_payment_entry.orders_awaiting_afn_log',
			return_value={},
		), patch(
			'eseller_suite.eseller_suite.doctype.amazon_payment_entry.amazon_payment_entry.sales_order_docstatus_map',
			return_value={},
		), patch(
			'eseller_suite.eseller_suite.doctype.amazon_payment_entry.amazon_payment_entry._sales_invoice_state',
			return_value={},
		):
			reason, error = build_pending_reasons([row], fetch_errors={'404-1': 'boom'})[row.name]

		self.assertIn('Amazon fetch failed', reason)
		self.assertEqual(error, 'boom')


class StubRepository:
	"""Stands in for AmazonRepository, counting what the sync actually asks for."""

	ORDER_ID_CHUNK_SIZE = 50

	def __init__(self, payloads=None, refunds=None):
		self._payloads = payloads or {}
		self._refunds = refunds or set()
		self.fetch_calls = []
		self.created = []
		self.financial_event_calls = []

	def fetch_order_payloads(self, order_ids):
		self.fetch_calls.append(list(order_ids))
		return ({oid: {'AmazonOrderId': oid} for oid in order_ids if oid in self._payloads}, {})

	def create_sales_order(self, payload):
		self.created.append(payload['AmazonOrderId'])
		return payload['AmazonOrderId']

	def list_financial_events(self, order_id):
		self.financial_event_calls.append(order_id)
		if order_id in self._refunds:
			return {'FinancialEvents': {'RefundEventList': [{}]}}
		return {'FinancialEvents': {}}


class TestOrderSyncTermination(FrappeTestCase):
	"""The old client loop could never exit while any row stayed stuck."""

	def _doc(self, rows):
		doc = AmazonPaymentEntry({'doctype': 'Amazon Payment Entry'})
		doc.payment_details = rows
		doc.name = 'AMZN-PAY-TEST'
		return doc

	def test_sync_stops_when_a_pass_makes_no_progress(self):
		row = make_row(order_id='404-1')
		doc = self._doc([row])
		repository = StubRepository(payloads={'404-1': {}})

		with patch(
			'eseller_suite.eseller_suite.doctype.amazon_payment_entry.amazon_payment_entry.get_active_repository',
			return_value=repository,
		), patch.object(doc, 'reload'), patch.object(doc, 'fetch_invoice_details'), patch.object(
			doc, 'annotate_pending_rows'
		), patch.object(doc, '_eligible_order_ids', return_value=(['404-1'], {})), patch(
			'eseller_suite.eseller_suite.doctype.amazon_payment_entry.amazon_payment_entry.submit_draft_amazon_invoices',
			return_value={},
		), patch(
			'eseller_suite.eseller_suite.doctype.amazon_payment_entry.amazon_payment_entry.sales_order_docstatus_map',
			return_value={},
		):
			summary = doc.execute_order_sync()

		# Pass 1 does the work; pass 2 sees the same pending count and stops.
		self.assertEqual(summary['passes'], 1)
		self.assertEqual(len(repository.fetch_calls), 1)

	def test_sync_stops_immediately_when_nothing_is_pending(self):
		doc = self._doc([make_row(ready_to_process=1)])
		repository = StubRepository()

		with patch(
			'eseller_suite.eseller_suite.doctype.amazon_payment_entry.amazon_payment_entry.get_active_repository',
			return_value=repository,
		), patch.object(doc, 'reload'), patch.object(doc, 'fetch_invoice_details'), patch.object(
			doc, 'annotate_pending_rows'
		):
			summary = doc.execute_order_sync()

		self.assertEqual(summary['passes'], 0)
		self.assertEqual(repository.fetch_calls, [])


class TestTargetedReturnPass(FrappeTestCase):
	"""The replacement for the old second sync.

	create_sales_order reads the Sales Order docstatus before creating it, so an
	order whose SO is created and submitted in one call never reaches the return
	branch. Only those orders need a second visit -- and only if they have refunds.
	"""

	def _reprocess(self, repository, payloads, so_before, so_after):
		doc = AmazonPaymentEntry({'doctype': 'Amazon Payment Entry'})
		with patch(
			'eseller_suite.eseller_suite.doctype.amazon_payment_entry.amazon_payment_entry.sales_order_docstatus_map',
			return_value=so_after,
		):
			return doc._reprocess_returns(repository, payloads, so_before)

	def test_newly_submitted_order_with_refunds_is_revisited(self):
		repository = StubRepository(refunds={'404-1'})

		count = self._reprocess(repository, {'404-1': {'AmazonOrderId': '404-1'}}, {}, {'404-1': 1})

		self.assertEqual(count, 1)
		self.assertEqual(repository.created, ['404-1'])

	def test_order_already_submitted_before_the_pass_is_not_revisited(self):
		"""It reached the return branch on its own during the main fetch."""
		repository = StubRepository(refunds={'404-1'})

		count = self._reprocess(
			repository, {'404-1': {'AmazonOrderId': '404-1'}}, {'404-1': 1}, {'404-1': 1}
		)

		self.assertEqual(count, 0)
		self.assertEqual(repository.created, [])

	def test_order_without_refunds_is_not_revisited(self):
		repository = StubRepository(refunds=set())

		count = self._reprocess(repository, {'404-1': {'AmazonOrderId': '404-1'}}, {}, {'404-1': 1})

		self.assertEqual(count, 0)
		self.assertEqual(repository.created, [])

	def test_order_whose_sales_order_stayed_draft_is_not_revisited(self):
		repository = StubRepository(refunds={'404-1'})

		count = self._reprocess(repository, {'404-1': {'AmazonOrderId': '404-1'}}, {}, {'404-1': 0})

		self.assertEqual(count, 0)


class TestSyncJobRecovery(FrappeTestCase):
	"""A worker killed mid-sync must not lock the document out for ever.

	This is the failure the old background implementation was abandoned over:
	the job dies, and the only way back is a manual intervention.
	"""

	def setUp(self):
		self.doc = AmazonPaymentEntry({'doctype': 'Amazon Payment Entry'})
		self.doc.name = 'AMZN-PAY-TEST'
		self.doc.in_progress = 0

	def test_running_sync_is_refused_with_a_way_out(self):
		self.doc.in_progress = 1

		with self.assertRaises(frappe.ValidationError) as caught:
			self.doc.sync_orders()

		self.assertIn('Reset Progress', str(caught.exception))

	def test_stale_job_is_discarded_before_enqueue(self):
		"""deduplicate=True would otherwise refuse the replacement for ever."""
		job = MagicMock()
		with patch(
			'frappe.utils.background_jobs.get_job', return_value=job
		), patch('frappe.enqueue') as enqueue, patch('frappe.db.set_value'):
			self.doc.sync_orders()

		job.delete.assert_called_once()
		enqueue.assert_called_once()

	def test_unreachable_queue_does_not_block_the_sync(self):
		with patch(
			'frappe.utils.background_jobs.get_job', side_effect=Exception('redis down')
		), patch('frappe.enqueue') as enqueue, patch('frappe.db.set_value'):
			self.doc.sync_orders()

		enqueue.assert_called_once()

	def test_refused_enqueue_leaves_the_document_unlocked(self):
		"""in_progress must never outlive a failed enqueue."""
		with patch(
			'frappe.utils.background_jobs.get_job', return_value=None
		), patch('frappe.enqueue', side_effect=Exception('queue full')), patch(
			'frappe.db.set_value'
		) as set_value:
			with self.assertRaises(Exception):
				self.doc.sync_orders()

		set_value.assert_not_called()

	def test_in_progress_is_cleared_even_when_the_sync_raises(self):
		doc = MagicMock()
		doc.execute_order_sync.side_effect = Exception('boom')
		with patch('frappe.get_doc', return_value=doc), patch(
			'frappe.db.set_value'
		) as set_value, patch('frappe.db.commit'), patch(
			'frappe.publish_realtime'
		), patch('frappe.log_error'):
			run_order_sync('AMZN-PAY-TEST')

		set_value.assert_called_once_with(
			'Amazon Payment Entry', 'AMZN-PAY-TEST', 'in_progress', 0, update_modified=False
		)


class TestReconcileButtonAgreesWithTheReason(FrappeTestCase):
	"""Telling an operator to use a button that is not on screen is worse than
	saying nothing. The message and the button come from one classifier, and
	this is the test that keeps them that way.
	"""

	def _state(self, submitted=0, draft=0, returns=0, so_docstatus=1):
		return (
			{'ORDER-1': so_docstatus},
			{'ORDER-1': {'submitted': submitted, 'draft': draft, 'returns': returns}},
		)

	def _check(self, row, so_state, si_state):
		reasons = build_pending_reasons([row])
		message = reasons[row.name][0]
		with patch(
			'eseller_suite.eseller_suite.doctype.amazon_payment_entry'
			'.amazon_payment_entry.sales_order_docstatus_map', return_value=so_state
		), patch(
			'eseller_suite.eseller_suite.doctype.amazon_payment_entry'
			'.amazon_payment_entry._sales_invoice_state', return_value=si_state
		), patch(
			'eseller_suite.eseller_suite.doctype.amazon_payment_entry'
			'.amazon_payment_entry.orders_awaiting_afn_log', return_value={}
		):
			offered = reconcilable_order_ids([row])
		return message, offered

	def _patched(self, row, so_state, si_state):
		mod = ('eseller_suite.eseller_suite.doctype.amazon_payment_entry'
		       '.amazon_payment_entry.')
		with patch(mod + 'sales_order_docstatus_map', return_value=so_state), patch(
			mod + '_sales_invoice_state', return_value=si_state
		), patch(mod + 'orders_awaiting_afn_log', return_value={}), patch(
			mod + '_invoice_errors_by_order', return_value={}
		):
			message = build_pending_reasons([row])[row.name][0]
			offered = reconcilable_order_ids([row])
		return message, offered

	def test_every_reason_naming_the_button_also_offers_it(self):
		cases = [
			('two submitted invoices', make_row(order_id='ORDER-1'), self._state(submitted=2)),
			('ambiguous returns', make_row(order_id='ORDER-1', transaction_type='Refund'),
			 self._state(submitted=1, returns=2)),
			('unmatched single invoice', make_row(order_id='ORDER-1'), self._state(submitted=1)),
			('draft invoice', make_row(order_id='ORDER-1'), self._state(draft=1)),
			('no sales order', make_row(order_id='ORDER-1'), self._state(so_docstatus=None)),
			('refund with no return', make_row(order_id='ORDER-1', transaction_type='Refund'),
			 self._state(submitted=1)),
			('unhandled type', make_row(order_id='ORDER-1', transaction_type='Chargeback'),
			 self._state(submitted=1)),
		]
		for label, row, (so_state, si_state) in cases:
			with self.subTest(label):
				so_state = {k: v for k, v in so_state.items() if v is not None}
				message, offered = self._patched(row, so_state, si_state)
				names_button = 'Reconcile Invoices' in message
				self.assertEqual(
					names_button, bool(offered),
					f'{label}: message={message!r} offered={offered!r}',
				)

	def test_unhandled_transaction_type_is_named_not_blamed_on_the_amount(self):
		row = make_row(order_id='ORDER-1', transaction_type='Chargeback')
		so_state, si_state = self._state(submitted=1)
		message, offered = self._patched(row, so_state, si_state)

		self.assertIn('Chargeback', message)
		self.assertIn('no processing rule', message)
		self.assertEqual(offered, [])

	def test_afn_blocked_order_is_never_offered_for_reconciliation(self):
		row = make_row(order_id='ORDER-1')
		mod = ('eseller_suite.eseller_suite.doctype.amazon_payment_entry'
		       '.amazon_payment_entry.')
		with patch(mod + 'orders_awaiting_afn_log', return_value={'ORDER-1': 'waiting'}), patch(
			mod + 'sales_order_docstatus_map', return_value={'ORDER-1': 1}
		), patch(mod + '_sales_invoice_state', return_value={'ORDER-1': {'submitted': 2, 'draft': 0, 'returns': 0}}):
			self.assertEqual(reconcilable_order_ids([row]), [])
