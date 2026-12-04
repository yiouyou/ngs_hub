"""Summarize independent order, sales, and cash ledgers by business date."""

from datetime import date, timedelta
from decimal import Decimal

CENT = Decimal("0.01")
METRICS = ("orders_confirmed", "order_adjustments", "order_cancellations", "shipping_change", "discount_change", "invoiced_net",
	"bank_net", "outstanding_delta")


def _bucket_end(day, period):
	if period == "Week":
		return day + timedelta(days=6 - day.weekday())
	if period == "Month":
		next_month = date(day.year + int(day.month == 12), day.month % 12 + 1, 1)
		return next_month - timedelta(days=1)
	if period == "Year":
		return date(day.year, 12, 31)
	raise ValueError("Choose Week, Month, or Year.")


def summarize(first, last, period, events):
	if first > last or (last - first).days > 3653:
		raise ValueError("Choose a reporting window of at most ten years.")
	result = []
	bucket = first
	while bucket <= last:
		end = min(_bucket_end(bucket, period), last)
		result.append({"from_date": bucket, "to_date": end, **dict.fromkeys(METRICS, Decimal("0.00"))})
		bucket = end + timedelta(days=1)

	index = 0
	opening = Decimal("0.00")
	for event_day, metric, amount in sorted(events, key=lambda row: row[0]):
		if metric not in METRICS:
			raise ValueError(f"Unknown report metric: {metric}")
		value = Decimal(str(amount)).quantize(CENT)
		if event_day < first:
			if metric == "outstanding_delta":
				opening += value
			continue
		if event_day > last:
			break
		while event_day > result[index]["to_date"]:
			index += 1
		result[index][metric] += value

	for row in result:
		row["opening_unpaid"] = opening
		opening += row.pop("outstanding_delta")
		row["closing_unpaid"] = opening
	return result
