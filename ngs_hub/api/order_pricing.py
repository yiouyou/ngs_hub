"""Exact totals from the order's current stored financial facts, never its quote."""

from decimal import Decimal

from ngs_hub.api.sequencing_pricing import decimal_value


def order_gross_total(order):
	return sum((decimal_value(row.get("amount")) for row in order.get("items", [])), Decimal(0))


def customer_discount(order):
	return decimal_value(order.get("customer_discount_amount") or 0)


def order_total(order):
	return order_gross_total(order) - customer_discount(order)
