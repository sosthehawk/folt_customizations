from frappe.model.document import Document

from folt_customizations import work_plan


class FoLTWorkPlan(Document):
	"""A programme's annual work plan and budget. The rules live in work_plan.py."""

	def validate(self):
		work_plan.validate(self)

	def on_submit(self):
		work_plan.supersede_previous(self)

	def on_trash(self):
		work_plan.refuse_delete(self)
