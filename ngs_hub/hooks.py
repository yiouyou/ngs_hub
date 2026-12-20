app_name = "ngs_hub"
app_title = "NGS Hub"
app_publisher = "sz"
app_description = "NGS Hub"
app_email = "zhuosong@gmail.com"
app_license = "mit"


before_install = "ngs_hub.install.prepare_install"
after_install = "ngs_hub.install.ensure_ngs_defaults"
after_migrate = "ngs_hub.install.ensure_ngs_defaults"

extend_doctype_class = {
	"Sales Order": ["ngs_hub.api.blanket_sales_order.BlanketSalesOrderMixin"],
	"Email Queue": [
		"ngs_hub.api.invoicing.InvoiceEmailQueueGuardMixin",
		"ngs_hub.api.qc_notifications.QCEmailQueueGuardMixin",
		"ngs_hub.api.finance_notices.FinanceEmailQueueGuardMixin",
	],
	"File": ["ngs_hub.api.invoice_files.InvoiceFileGuardMixin", "ngs_hub.api.lims_files.DeliverableFileGuardMixin"],
}

doc_events = {
	"File": {"after_insert": "ngs_hub.api.purchase_authorization.queue_purchase_attachment"},
	"Sales Order": {"before_validate": "ngs_hub.api.erpnext_sync.restore_ngs_sales_order_discount"},
	"NGS Order": {
		"on_update": "ngs_hub.api.order_value_events.record_order_value",
		"on_cancel": "ngs_hub.api.order_value_events.record_order_value",
	},
}

scheduler_events = {
	"cron": {"*/5 * * * *": [
		"ngs_hub.api.qc_notifications.queue_pending_notices",
		"ngs_hub.api.prepayments.apply_verified_prepayments",
		"ngs_hub.api.finance_notices.queue_finance_notices",
	]},
}

fixtures = [
	# 权限与用户配置
	{"dt": "Role", "filters": [["name", "in", ["NGS Internal Staff", "NGS External Customer"]]]},
	{
		"dt": "Server Script",
		"filters": [
			[
				"name",
				"in",
				[
					"Send Email on SingleCell LIB QC PASS",
					"Send Email on RNAseq LIB QC PASS",
					"Send Email on Meta LIB QC PASS",
					"Send Email on DNAseq LIB QC PASS",
					"Sync Customer and User - Add",
					"Sync Customer and User - Del",
				],
			]
		],
	},
	# 工作区和仪表盘
	{"dt": "Workspace", "filters": [["name", "in", ["NGS Hub", "NGS Boot", "NGS QC Fail"]]]},
	{"dt": "Workspace Sidebar", "filters": [["name", "in", ["NGS Hub", "NGS Boot", "NGS QC Fail"]]]},
	{"dt": "Desktop Icon", "filters": [["name", "in", ["NGS Hub", "NGS Boot", "NGS QC Fail"]]]},
	# 物料与库存
	{
		"dt": "UOM",
		"filters": [
			[
				"name",
				"in",
				["uL", "mL", "L", "Prep", "Reaction", "Piece", "Pack", "Box", "Gb", "Hour", "Sample"],
			]
		],
	},
	{"dt": "UOM Category", "filters": [["name", "in", ["Volume", "Quantity", "Data Volume"]]]},
	{"dt": "UOM Conversion Factor", "filters": [["from_uom", "in", ["mL", "uL", "L"]]]},
	# Nested exports are loaded as insert-only seeds by ngs_hub.install.
	{"dt": "NGS Service Catalog", "prefix": "catalog/seed", "filters": [["service_code", "in", ["BULK_RNASEQ_20M", "RNA_DENOVO_ASSEMBLY", "WGS_30X", "DNA_EXTRACTION_STANDARD", "DNA_EXTRACTION_BLOOD_SALIVA_SWAB", "MICROBIAL_GENOME_LT_7M", "MICROBIAL_GENOME_7_20M", "MICROBIAL_GENOME_20_60M", "SHOTGUN_META_20M", "SHOTGUN_ANALYSIS", "10X_3_TRANSCRIPTOME", "10X_5_TRANSCRIPTOME", "10X_5_VDJ", "10X_5_TRANSCRIPTOME_VDJ", "SEQ_ONLY_10B_LANE", "SEQ_ONLY_25B_LANE", "SEQ_ONLY_1M_READS", "SEQ_ONLY_1M_READS_201_600", "SEQ_ONLY_1M_READS_601_1200", "SEQ_ONLY_1M_READS_OVER_1200", "DNA_SMALL_FRAGMENT_PREP", "DNA_SMALL_FRAGMENT_1M", "EXTRA_SEQUENCING_1M", "ONSITE_SERVICE", "TISSUE_DISSOCIATION", "NUCLEI_EXTRACTION", "LIBRARY_QC"]]]},
	# {
	# 	"dt": "Item",
	# 	"filters": [
	# 		[
	# 			"item_name",
	# 			"in",
	# 			[
	# 				"SingleCell Wetlab",
	# 				"Meta Wetlab",
	# 				"RNAseq Wetlab",
	# 				"SingleCell Bioinfo",
	# 				"Meta Bioinfo",
	# 				"RNAseq Bioinfo",
	# 				"Sequencing Outsource",
	# 				"Customized Data Analysis",
	# 				"SingleCell Package",
	# 				"Meta Package",
	# 				"RNAseq Package",
	# 			],
	# 		]
	# 	],
	# },
	# {"dt": "Role Profile", "filters": [["name", "in", ["NGS Customer"]]]},
	# {"dt": "Module Profile", "filters": [["name", "in", ["NGS Customer"]]]},
]


# Apps
# ------------------

required_apps = ["erpnext"]

# Each item in the list will be shown as an app in the apps page
add_to_apps_screen = [
	{
		"name": "ngs_hub",
		"logo": "/assets/ngs_hub/logo.png",
		"title": "NGS Hub",
		"route": "/app/ngs-hub",
		"has_permission": "ngs_hub.api.permission.has_app_permission",
	}
]

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
# app_include_css = "/assets/ngs_hub/css/ngs_hub.css"
# app_include_js = "/assets/ngs_hub/js/ngs_hub.js"

# include js, css files in header of web template
web_include_css = "/assets/ngs_hub/css/portal.css?v=20260620d"
web_include_js = "/assets/ngs_hub/js/portal.js?v=20260620e"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "ngs_hub/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
# doctype_js = {"doctype" : "public/js/doctype.js"}
doctype_js = {
	"NGS Quote": "public/js/desk_item_details.js",
	"NGS Order": "public/js/desk_item_details.js",
	"NGS DNAseq Library Construction": "public/js/publish_library_qc.js",
	"NGS RNAseq Library Construction": "public/js/publish_library_qc.js",
	"NGS SingleCell Library Construction": "public/js/publish_library_qc.js",
	"NGS Meta Library Construction": "public/js/publish_library_qc.js",
}
# doctype_list_js = {"doctype" : "public/js/doctype_list.js"}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Svg Icons
# ------------------
# include app icons in desk
# app_include_icons = "ngs_hub/public/icons.svg"

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

get_website_user_home_page = "ngs_hub.api.portal.get_ngs_home_page"

website_route_rules = [
	{"from_route": "/portal", "to_route": "ngs_home"},
	{"from_route": "/me", "to_route": "ngs_register"},
]

# website user home page (by Role)
# role_home_page = {
# 	"Role": "home_page"
# }

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# Jinja
# ----------

# add methods and filters to jinja environment
# jinja = {
# 	"methods": "ngs_hub.utils.jinja_methods",
# 	"filters": "ngs_hub.utils.jinja_filters"
# }

# Installation
# ------------

# before_install = "ngs_hub.install.before_install"
# after_install = "ngs_hub.install.after_install"

# Uninstallation
# ------------

# before_uninstall = "ngs_hub.uninstall.before_uninstall"
# after_uninstall = "ngs_hub.uninstall.after_uninstall"

# Integration Setup
# ------------------
# To set up dependencies/integrations with other apps
# Name of the app being installed is passed as an argument

# before_app_install = "ngs_hub.utils.before_app_install"
# after_app_install = "ngs_hub.utils.after_app_install"

# Integration Cleanup
# -------------------
# To clean up dependencies/integrations with other apps
# Name of the app being uninstalled is passed as an argument

# before_app_uninstall = "ngs_hub.utils.before_app_uninstall"
# after_app_uninstall = "ngs_hub.utils.after_app_uninstall"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "ngs_hub.notifications.get_notification_config"

# Permissions
# -----------
# Permissions evaluated in scripted ways

# permission_query_conditions = {
# 	"Event": "frappe.desk.doctype.event.event.get_permission_query_conditions",
# }
#
# has_permission = {
# 	"Event": "frappe.desk.doctype.event.event.has_permission",
# }

# DocType Class
# ---------------
# Override standard doctype classes

# override_doctype_class = {
# 	"ToDo": "custom_app.overrides.CustomToDo"
# }

# Document Events
# ---------------
# Hook on document methods and events

# doc_events = {
# 	"*": {
# 		"on_update": "method",
# 		"on_cancel": "method",
# 		"on_trash": "method"
# 	}
# }

# Scheduled Tasks
# ---------------

# scheduler_events = {
# 	"all": [
# 		"ngs_hub.tasks.all"
# 	],
# 	"daily": [
# 		"ngs_hub.tasks.daily"
# 	],
# 	"hourly": [
# 		"ngs_hub.tasks.hourly"
# 	],
# 	"weekly": [
# 		"ngs_hub.tasks.weekly"
# 	],
# 	"monthly": [
# 		"ngs_hub.tasks.monthly"
# 	],
# }

# Testing
# -------

# before_tests = "ngs_hub.install.before_tests"

# Overriding Methods
# ------------------------------
#
# override_whitelisted_methods = {
# 	"frappe.desk.doctype.event.event.get_events": "ngs_hub.event.get_events"
# }
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
# override_doctype_dashboards = {
# 	"Task": "ngs_hub.task.get_dashboard_data"
# }

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]

# Ignore links to specified DocTypes when deleting documents
# -----------------------------------------------------------

# ignore_links_on_delete = ["Communication", "ToDo"]

# Request Events
# ----------------
# before_request = ["ngs_hub.utils.before_request"]
# after_request = ["ngs_hub.utils.after_request"]

# Job Events
# ----------
# before_job = ["ngs_hub.utils.before_job"]
# after_job = ["ngs_hub.utils.after_job"]

# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication and authorization
# --------------------------------

# auth_hooks = [
# 	"ngs_hub.auth.validate"
# ]

# Automatically update python controller files with type annotations for this app.
# export_python_type_annotations = True

# default_log_clearing_doctypes = {
# 	"Logging DocType Name": 30  # days to retain logs
# }
