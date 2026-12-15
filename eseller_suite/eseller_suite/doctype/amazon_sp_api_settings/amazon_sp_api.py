# Copyright (c) 2024, efeone and contributors
# For license information, please see license.txt

import time
import urllib.parse

import frappe
import json
from requests import request

__all__ = [
	"SPAPIError",
	"SPAPIThrottled",
	"Finances",
	"Orders",
	"CatalogItems",
	"FulfillmentInbound",
	"SupplySources",
]


# https://github.com/amzn/selling-partner-api-docs/blob/main/guides/en-US/developer-guide/SellingPartnerApiDeveloperGuide.md#selling-partner-api-endpoints
MARKETPLACES = {
	"North America": {
		"CA": "A2EUQ1WTGCTBG2",
		"US": "ATVPDKIKX0DER",
		"MX": "A1AM78C64UM0Y8",
		"BR": "A2Q3Y263D00KWC",
		"AWS Region": "us-east-1",
		"Endpoint": "https://sellingpartnerapi-na.amazon.com",
	},
	"Europe": {
		"ES": "A1RKKUPIHCS9HS",
		"GB": "A1F83G8C2ARO7P",
		"FR": "A13V1IB3VIYZZH",
		"NL": "A1805IZSGTT6HS",
		"DE": "A1PA6795UKMFR9",
		"IT": "APJ6JRA9NG5V4",
		"SE": "A2NODRKZP88ZB9",
		"PL": "A1C3SOZRARQ6R3",
		"EG": "ARBP9OOSHTCHU",
		"TR": "A33AVAJ2PDY3EV",
		"SA": "A17E79C6D8DWNP",
		"AE": "A2VIGQ35RCS4UG",
		"IN": "A21TJRUUN4KGV",
		"AWS Region": "eu-west-1",
		"Endpoint": "https://sellingpartnerapi-eu.amazon.com",
	},
	"Far East": {
		"SG": "A19VAU5U5O7RUS",
		"AU": "A39IBJ37TRP1C6",
		"JP": "A1VC38T7YXB528",
		"AWS Region": "us-west-2",
		"Endpoint": "https://sellingpartnerapi-fe.amazon.com",
	},
}

# Following code is adapted from https://github.com/andrewjroth/requests-auth-aws-sigv4 under the Apache License 2.0 with minor changes.

# Copyright 2020 Andrew J Roth <andrew@andrewjroth.com>

# Redistribution and use in source and binary forms, with or without modification, are permitted provided that the following conditions are met:

# 1. Redistributions of source code must retain the above copyright notice, this list of conditions and the following disclaimer.

# 2. Redistributions in binary form must reproduce the above copyright notice, this list of conditions and the following disclaimer in the documentation and/or other materials provided with the distribution.

# 3. Neither the name of the copyright holder nor the names of its contributors may be used to endorse or promote products derived from this software without specific prior written permission.


class SPAPIError(Exception):
	"""
	Main SP-API Exception class
	"""

	def __init__(self, *args, **kwargs) -> None:
		self.error = kwargs.get("error", "-")
		self.error_description = kwargs.get("error_description", "-")
		super().__init__(*args)


class SPAPIThrottled(SPAPIError):
	"""
	Raised when Amazon keeps returning 429 after the backoff is exhausted.

	Kept distinct from SPAPIError so callers can tell "come back later" apart
	from "this request is wrong". A throttle must never be treated as a fatal
	error that disables the integration.
	"""


class SPAPI(object):
	"""Base Amazon SP-API class"""

	# https://github.com/amzn/selling-partner-api-docs/blob/main/guides/en-US/developer-guide/SellingPartnerApiDeveloperGuide.md#connecting-to-the-selling-partner-api
	AUTH_URL = "https://api.amazon.com/auth/o2/token"

	BASE_URI = "/"

	# 429 backoff: 2s, 4s, 8s, 16s, 32s, capped at MAX_THROTTLE_DELAY
	MAX_THROTTLE_RETRIES = 5
	THROTTLE_BASE_DELAY = 2
	MAX_THROTTLE_DELAY = 60

	def __init__(
		self,
		client_id: str,
		client_secret: str,
		refresh_token: str,
		country_code: str = "IN",
	) -> None:
		self.client_id = client_id
		self.client_secret = client_secret
		self.refresh_token = refresh_token
		self.country_code = country_code
		self.region, self.endpoint, self.marketplace_id = Util.get_marketplace_data(
			country_code
		)

	def get_access_token(self) -> str:
		data = {
			"grant_type": "refresh_token",
			"client_id": self.client_id,
			"client_secret": self.client_secret,
			"refresh_token": self.refresh_token,
		}

		headers = {"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"}

		encoded_body = urllib.parse.urlencode(data)

		response = request(
			method="POST", url=self.AUTH_URL, data=encoded_body, headers=headers
		)

		result = response.json()
		if response.status_code == 200:
			return result.get("access_token")

		exception = SPAPIError(
			error=result.get("error"), error_description=result.get("error_description")
		)
		raise exception

	def get_headers(self) -> dict:
		return {"x-amz-access-token": self.get_access_token(), "Content-Type": "application/json; charset=utf-8"}

	@staticmethod
	def _mask_headers(
		headers: dict,
		hide_keys=("authorization", "x-amz-access-token", "x-amz-security-token"),
	) -> dict:
		"""Return a copy of headers with sensitive values masked for logging."""
		masked = {}
		for k, v in (headers or {}).items():
			lk = k.lower()
			if any(h in lk for h in hide_keys):
				masked[k] = "***MASKED***"
			else:
				masked[k] = v
		return masked

	def _throttle_delay(self, response, attempt: int) -> float:
		"""Seconds to wait before retrying a 429, honouring Retry-After if sent."""
		retry_after = response.headers.get("Retry-After")
		if retry_after:
			try:
				return min(float(retry_after), self.MAX_THROTTLE_DELAY)
			except ValueError:
				pass
		return min(self.THROTTLE_BASE_DELAY * (2**attempt), self.MAX_THROTTLE_DELAY)

	def make_request(
		self,
		method: str = "GET",
		append_to_base_uri: str = "",
		params: dict = None,
		data: dict = None,
	) -> dict:
		if isinstance(params, dict):
			params = Util.remove_empty(params)
		if isinstance(data, dict):
			data = Util.remove_empty(data)

		url = self.endpoint + self.BASE_URI + append_to_base_uri
		headers = self.get_headers()

		try:
			# Amazon throttles per operation, and some quotas are as low as one
			# request per minute. A 429 means "come back later", so absorb it
			# here instead of letting the caller treat it as a hard failure.
			for attempt in range(self.MAX_THROTTLE_RETRIES + 1):
				response = request(
					method=method,
					url=url,
					params=params,
					data=data,
					headers=headers,
					timeout=30,  # optional but safer
				)

				if response.status_code != 429:
					break

				if attempt == self.MAX_THROTTLE_RETRIES:
					raise SPAPIThrottled(
						f"Throttled by Amazon after {attempt + 1} attempts: {url}",
						error="QuotaExceeded",
						error_description=(
							f"{method} {url} returned 429 on every attempt. "
							"Reduce the batch size or retry later."
						),
					)

				time.sleep(self._throttle_delay(response, attempt))

			# Log request + response if not 2xx
			if response.status_code < 200 or response.status_code >= 300:
				frappe.log_error(
					title="Amazon SP-API Request Error",
					message=(
						f"METHOD: {method}\n"
						f"URL: {response.url}\n"
						f"Headers: {self._mask_headers(headers)}\n"
						f"Params: {params}\n"
						f"Data: {data}\n\n"
						f"Status: {response.status_code}\n"
						f"Response: {response.text}"
					),
				)
				response.raise_for_status()

			# Store request/response details for logging
			try:
				response_json = response.json()
			except Exception:
				response_json = {"error": "Failed to parse JSON", "text": response.text}

			return response_json

		except Exception as e:
			# Capture traceback + partial response (if any)
			body = ""
			if "response" in locals():
				body = f"\nStatus: {response.status_code}\nResponse: {response.text}"
				try:
					response_json = response.json()
				except Exception:
					response_json = {"error": str(e), "text": response.text}
			else:
				response_json = {"error": str(e)}

			frappe.log_error(
				title="Amazon SP-API Exception",
				message=(
					f"METHOD: {method}\n"
					f"URL: {url}\n"
					f"Params: {params}\n"
					f"Data: {data}\n\n"
					f"Exception: {str(e)}{body}\n"
					f"Traceback:\n{frappe.get_traceback()}"
				),
			)
			# Re-raise so caller sees failure
			raise

	def set_list_param(self, key: str, values: str | list, data: dict) -> None:
		"""SP-API expects list query params comma separated. The MWS-style
		`key[0]` form is silently ignored, so the filter never reaches Amazon
		and the request is judged as if the param had been left out."""
		if isinstance(values, str):
			values = values.split(",")

		if not values:
			return

		values = [str(value).strip() for value in values if str(value).strip()]
		if values:
			data[key] = ",".join(values)


class Finances(SPAPI):
	"""Amazon Finances API"""

	BASE_URI = "/finances/v0/"

	def list_financial_events_by_order_id(
		self, order_id: str, max_results: int = None, next_token: str = None
	) -> dict:
		"""Returns all financial events for the specified order."""
		append_to_base_uri = f"orders/{order_id}/financialEvents"
		data = dict(MaxResultsPerPage=max_results, NextToken=next_token)
		return self.make_request(append_to_base_uri=append_to_base_uri, params=data)


class Orders(SPAPI):
	"""Amazon Orders API"""

	BASE_URI = "/orders/v0/orders"

	def get_orders(
		self,
		created_after: str = None,
		created_before: str = None,
		last_updated_after: str = None,
		last_updated_before: str = None,
		order_statuses: list = None,
		marketplace_ids: list = None,
		fulfillment_channels: list = None,
		payment_methods: list = None,
		buyer_email: str = None,
		seller_order_id: str = None,
		max_results: int = 100,
		easyship_shipment_statuses: list = None,
		next_token: str = None,
		amazon_order_ids: str | list = None,
		actual_fulfillment_supply_source_id: str = None,
		is_ispu: bool = False,
		store_chain_store_id: str = None,
	) -> dict:
		"""Returns orders created or updated during the time frame indicated by the specified parameters. You can also apply a range of filtering criteria to narrow the list of orders returned. If NextToken is present, that will be used to retrieve the orders instead of other criteria."""
		data = dict(
			CreatedAfter=created_after,
			CreatedBefore=created_before,
			LastUpdatedAfter=last_updated_after,
			LastUpdatedBefore=last_updated_before,
			BuyerEmail=buyer_email,
			SellerOrderId=seller_order_id,
			MaxResultsPerPage=max_results,
			NextToken=next_token,
			ActualFulfillmentSupplySourceId=actual_fulfillment_supply_source_id,
			IsISPU=is_ispu,
			StoreChainStoreId=store_chain_store_id,
		)

		self.set_list_param("OrderStatuses", order_statuses, data)
		self.set_list_param("MarketplaceIds", marketplace_ids, data)
		self.set_list_param("FulfillmentChannels", fulfillment_channels, data)
		self.set_list_param("PaymentMethods", payment_methods, data)
		self.set_list_param("EasyShipShipmentStatuses", easyship_shipment_statuses, data)

		if not marketplace_ids:
			self.set_list_param("MarketplaceIds", [self.marketplace_id], data)

		if amazon_order_ids:
			# Amazon rejects AmazonOrderIds combined with a date range, so the
			# date filters are dropped whenever explicit IDs are asked for.
			for date_key in ("CreatedAfter", "CreatedBefore", "LastUpdatedAfter", "LastUpdatedBefore"):
				data.pop(date_key, None)

			self.set_list_param("AmazonOrderIds", amazon_order_ids, data)

		return self.make_request(params=data)

	def get_order_items(self, order_id: str, next_token: str = None) -> dict:
		"""Returns detailed order item information for the order indicated by the specified order ID. If NextToken is provided, it's used to retrieve the next page of order items."""
		append_to_base_uri = f"/{order_id}/orderItems"
		data = dict(NextToken=next_token)
		return self.make_request(append_to_base_uri=append_to_base_uri, params=data)

	def get_order(self, order_id: str) -> dict:
		"""Method to get a Particular Order"""
		append_to_base_uri = f"/{order_id}"
		return self.make_request(append_to_base_uri=append_to_base_uri)

	def get_buyer_info(self, order_id: str) -> dict:
		"""Method to get Buyer Info for a Particular Order"""
		append_to_base_uri = f"/{order_id}/buyerInfo"
		return self.make_request(append_to_base_uri=append_to_base_uri)


class CatalogItems(SPAPI):
	"""Amazon Catalog Items API"""

	BASE_URI = "/catalog/2022-04-01"

	def get_catalog_item(
		self,
		asin: str,
		marketplace_id: str = None,
	) -> dict:
		"""Returns a specified item and its attributes."""
		if not marketplace_id:
			marketplace_id = self.marketplace_id

		append_to_base_uri = f"/items/{asin}?marketplaceIds=A21TJRUUN4KGV&includedData=attributes"
		data = dict(marketplaceIds=marketplace_id)

		return self.make_request(append_to_base_uri=append_to_base_uri, params=data)


class FulfillmentInbound(SPAPI):
	"""Amazon Fulfillment Inbound API"""

	BASE_URI = "/fba/inbound/2024-03-20/"

	def get_fulfillment_centers(self) -> dict:
		"""Returns a list of fulfillment centers available to the seller."""
		# Note: This endpoint may not be available in all marketplaces or may require specific permissions
		# Alternative: Fulfillment centers are often returned in shipment plans or other inbound operations
		append_to_base_uri = "fulfillmentCenters"
		return self.make_request(append_to_base_uri=append_to_base_uri)


class SupplySources(SPAPI):
	"""Amazon Supply Sources API"""

	BASE_URI = "/supplySources/2020-07-01/"

	def get_supply_sources(
		self, page_size: int = 100, next_page_token: str = None
	) -> dict:
		"""Returns a list of supply sources available to the seller."""
		# Note: This endpoint may not be available in all marketplaces or may require specific permissions
		append_to_base_uri = "supplySources"
		params = {"pageSize": page_size}
		if next_page_token:
			params["nextPageToken"] = next_page_token
		return self.make_request(append_to_base_uri=append_to_base_uri, params=params)


class ReportAPIs(SPAPI):
	BASE_URI = "/reports/2021-06-30/"

	def create_report(self, report_type: str, data_start_time: str, data_end_time: str) -> dict:
		"""Creates a report. Returns a reportId that can be used to retrieve the report when it's ready."""
		data = json.dumps({
			"reportType": report_type,
			"dataStartTime": data_start_time,
			"dataEndTime": data_end_time,
			"marketplaceIds": [self.marketplace_id],
		})
		return self.make_request(method="POST", append_to_base_uri="reports", data=data)

	def get_report_document(self, report_id: str) -> dict:
		"""Return report document status along with report document id"""
		append_to_base_uri = f"reports/{report_id}"
		return self.make_request(append_to_base_uri=append_to_base_uri)

	def get_report_document_url(self, report_doc_id: str) -> dict:
		"""Returns the contents of a report document, if the report is available for retrieval. Returns a temporary URL to the report document in Amazon S3 if the report is ready for download."""
		append_to_base_uri = f"documents/{report_doc_id}"
		return self.make_request(append_to_base_uri=append_to_base_uri)


class Util:
	@staticmethod
	def get_marketplace(country_code):
		for selling_region in MARKETPLACES:
			for country in MARKETPLACES.get(selling_region):
				if country_code == country:
					return MARKETPLACES.get(selling_region)
		else:
			raise KeyError(f"Invalid Country Code: {country_code}")

	@staticmethod
	def get_marketplace_data(country_code):
		marketplace = Util.get_marketplace(country_code)
		region = marketplace.get("AWS Region")
		endpoint = marketplace.get("Endpoint")
		marketplace_id = marketplace.get(country_code)

		return region, endpoint, marketplace_id

	@staticmethod
	def remove_empty(dict):
		"""
		Helper function that removes all keys from a dictionary (dict), that have an empty value.
		"""
		for key in list(dict):
			if not dict[key]:
				del dict[key]
		return dict
