frappe.query_reports["NGS Finance Activity"] = {
	filters: [
		{fieldname: "from_date", label: __("From Date"), fieldtype: "Date", reqd: 1,
			default: frappe.datetime.add_months(frappe.datetime.get_today(), -1)},
		{fieldname: "to_date", label: __("To Date"), fieldtype: "Date", reqd: 1,
			default: frappe.datetime.get_today()},
		{fieldname: "period", label: __("Period"), fieldtype: "Select", reqd: 1,
			options: "Week\nMonth\nYear", default: "Month"},
		{fieldname: "customer", label: __("Customer"), fieldtype: "Link", options: "NGS Customer"},
		{fieldname: "account_owner", label: __("Account Owner"), fieldtype: "Link", options: "User"},
		{fieldname: "order_category", label: __("Order Change Category"), fieldtype: "Select",
			options: "\nService\nShipping\nReturn Fee\nProcessing Fee\nDiscount"},
		{fieldname: "service", label: __("Order Service"), fieldtype: "Link", options: "NGS Service Catalog"},
	],
};
