# Copyright (c) 2024, efeone and Contributors
# See license.txt

from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from eseller_suite.eseller_suite.doctype.amazon_sp_api_settings.amazon_repository import (
	AmazonRepository,
)
from eseller_suite.eseller_suite.doctype.amazon_sp_api_settings.amazon_sp_api import (
	SPAPI,
	SPAPIThrottled,
)


def make_repository():
	"""An AmazonRepository with no credentials and no network."""
	repository = AmazonRepository.__new__(AmazonRepository)
	repository.amz_setting = frappe._dict(name='TEST', max_retry_limit=3, enable_sync=1)
	repository.instance_params = {}
	repository._raw_order_items_cache = {}
	repository._order_items_cache = {}
	repository._financial_events_cache = {}
	return repository


class TestChunkedOrderFetch(FrappeTestCase):
	"""getOrders filters by order status, so an order in an unexpected state is
	absent from the response with no error. Every requested ID must still be
	accounted for."""

	def test_ids_the_chunk_omits_fall_back_to_a_single_fetch(self):
		repository = make_repository()
		single_fetches = []

		def fake_call(sp_api_method, **kwargs):
			if 'order_id' in kwargs:
				single_fetches.append(kwargs['order_id'])
				return {'AmazonOrderId': kwargs['order_id']}
			# The chunk returns only one of the two requested orders.
			return {'Orders': [{'AmazonOrderId': '404-1'}]}

		with patch.object(repository, 'call_sp_api_method', side_effect=fake_call), patch.object(
			repository, 'get_orders_instance', return_value=MagicMock()
		), patch.object(frappe.db, 'get_single_value', return_value=1):
			payloads, errors = repository.fetch_order_payloads(['404-1', '404-2'])

		self.assertEqual(set(payloads), {'404-1', '404-2'})
		self.assertEqual(single_fetches, ['404-2'])
		self.assertEqual(errors, {})

	def test_an_order_amazon_cannot_return_is_reported_not_dropped(self):
		repository = make_repository()

		with patch.object(repository, 'call_sp_api_method', return_value=None), patch.object(
			repository, 'get_orders_instance', return_value=MagicMock()
		), patch.object(frappe.db, 'get_single_value', return_value=0):
			payloads, errors = repository.fetch_order_payloads(['404-1'])

		self.assertEqual(payloads, {})
		self.assertIn('404-1', errors)

	def test_duplicate_order_ids_are_fetched_once(self):
		repository = make_repository()

		with patch.object(
			repository, 'call_sp_api_method', return_value={'AmazonOrderId': '404-1'}
		) as call, patch.object(
			repository, 'get_orders_instance', return_value=MagicMock()
		), patch.object(frappe.db, 'get_single_value', return_value=0):
			payloads, _errors = repository.fetch_order_payloads(['404-1', '404-1'])

		self.assertEqual(list(payloads), ['404-1'])
		self.assertEqual(call.call_count, 1)


class TestOrderCaching(FrappeTestCase):
	"""create_sales_order used to request the same payloads up to three times."""

	def test_raw_order_items_are_fetched_once_per_run(self):
		repository = make_repository()

		with patch.object(
			repository, 'call_sp_api_method', return_value={'OrderItems': [{'SellerSKU': 'A'}]}
		) as call, patch.object(repository, 'get_orders_instance', return_value=MagicMock()):
			repository.get_raw_order_items('404-1')
			repository.get_raw_order_items('404-1')

		self.assertEqual(call.call_count, 1)

	def test_financial_events_are_fetched_once_per_run(self):
		repository = make_repository()

		with patch.object(repository, 'call_sp_api_method', return_value={}) as call, patch.object(
			repository, 'get_finances_instance', return_value=MagicMock()
		):
			repository.list_financial_events('404-1')
			repository.list_financial_events('404-1')

		self.assertEqual(call.call_count, 1)

	def test_clearing_the_cache_forces_a_refetch(self):
		repository = make_repository()

		with patch.object(repository, 'call_sp_api_method', return_value={}) as call, patch.object(
			repository, 'get_finances_instance', return_value=MagicMock()
		):
			repository.list_financial_events('404-1')
			repository.clear_order_cache('404-1')
			repository.list_financial_events('404-1')

		self.assertEqual(call.call_count, 2)


class TestThrottleHandling(FrappeTestCase):
	"""A throttle is "come back later", not a broken integration. Treating it as
	fatal is what disabled sync on the live site."""

	def test_throttle_does_not_disable_sync(self):
		repository = make_repository()
		saved = []
		repository.amz_setting.save = lambda *a, **k: saved.append(True)

		def throttled(**kwargs):
			raise SPAPIThrottled('throttled', error='QuotaExceeded', error_description='429')

		with self.assertRaises(SPAPIThrottled):
			repository.call_sp_api_method(sp_api_method=throttled)

		self.assertEqual(repository.amz_setting.enable_sync, 1)
		self.assertEqual(saved, [])

	def test_retry_after_header_is_honoured(self):
		response = MagicMock()
		response.headers = {'Retry-After': '7'}

		delay = SPAPI._throttle_delay(SPAPI.__new__(SPAPI), response, attempt=0)

		self.assertEqual(delay, 7)

	def test_backoff_grows_and_is_capped(self):
		response = MagicMock()
		response.headers = {}
		spapi = SPAPI.__new__(SPAPI)

		self.assertEqual(spapi._throttle_delay(response, attempt=0), 2)
		self.assertEqual(spapi._throttle_delay(response, attempt=1), 4)
		self.assertEqual(spapi._throttle_delay(response, attempt=20), SPAPI.MAX_THROTTLE_DELAY)


class TestOrderIdSerialisation(FrappeTestCase):
	"""Every list param had used the MWS-style `key[0]` form, which SP-API
	ignores. With AmazonOrderIds dropped and the date filters removed
	alongside it, Amazon answered 400 InvalidInput."""

	def _params(self, amazon_order_ids):
		orders_api = SPAPI.__new__(SPAPI)
		orders_api.endpoint = 'https://example.invalid'
		orders_api.marketplace_id = 'A21TJRUUN4KGV'

		from eseller_suite.eseller_suite.doctype.amazon_sp_api_settings.amazon_sp_api import Orders

		orders_api.__class__ = Orders
		with patch.object(Orders, 'make_request', return_value={}) as request:
			orders_api.get_orders(
				last_updated_after='2026-01-01',
				order_statuses=['Shipped', 'Canceled'],
				amazon_order_ids=amazon_order_ids,
			)
		return request.call_args.kwargs['params']

	def test_multiple_ids_are_comma_separated(self):
		params = self._params(['404-1', '404-2'])

		self.assertEqual(params['AmazonOrderIds'], '404-1,404-2')

	def test_a_single_id_string_still_works(self):
		params = self._params('404-1')

		self.assertEqual(params['AmazonOrderIds'], '404-1')

	def test_a_comma_joined_string_is_not_treated_as_one_id(self):
		"""The desk dialog and AFN Order Shipment Log both join with commas."""
		params = self._params('404-1, 404-2')

		self.assertEqual(params['AmazonOrderIds'], '404-1,404-2')

	def test_other_list_params_are_comma_separated(self):
		params = self._params(None)

		self.assertEqual(params['OrderStatuses'], 'Shipped,Canceled')
		self.assertEqual(params['MarketplaceIds'], 'A21TJRUUN4KGV')
		self.assertEqual(params['LastUpdatedAfter'], '2026-01-01')

	def test_date_filters_are_dropped_when_ids_are_given(self):
		"""Amazon rejects AmazonOrderIds combined with a date range."""
		params = self._params(['404-1'])

		self.assertNotIn('LastUpdatedAfter', params)
