import frappe
from erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle import SerialandBatchBundle
from frappe import _, bold


# override_doctype_class for Serial and Batch Bundle: allows bundles whose rows are per Container.
class CustomSerialandBatchBundle(SerialandBatchBundle):
	# Container bundles repeat the same batch on each container row, so skip the duplicate-batch check
	def validate_duplicate_serial_and_batch_no(self):
		# Skip validation if custom_has_container is True
		# custom_has_container may not exist on Serial and Batch Bundle; use .get() to avoid AttributeError
		if self.get("custom_has_container"):
			return

		# Call the parent class's method for validation
		super().validate_duplicate_serial_and_batch_no()

	def validate_serial_and_batch_no(self):
		"""Standard validation, but also accepts items tracked only by Container."""
		if self.item_code and not self.has_serial_no and not self.has_batch_no and not self.get("custom_has_container"):
			msg = f"The Item {self.item_code} does not have Serial No or Batch No or Container No"
			frappe.throw(_(msg))

		serial_nos = []
		batch_nos = []

		serial_batches = {}
		for row in self.entries:
			if not row.qty and row.batch_no and not row.serial_no:
				frappe.throw(
					_("At row {0}: Qty is mandatory for the batch {1}").format(
						bold(row.idx), bold(row.batch_no)
					)
				)

			if self.has_serial_no and not row.serial_no:
				frappe.throw(
					_("At row {0}: Serial No is mandatory for Item {1}").format(
						bold(row.idx), bold(self.item_code)
					),
					title=_("Serial No is mandatory"),
				)

			if self.has_batch_no and not row.batch_no:
				frappe.throw(
					_("At row {0}: Batch No is mandatory for Item {1}").format(
						bold(row.idx), bold(self.item_code)
					),
					title=_("Batch No is mandatory"),
				)

			if row.serial_no:
				serial_nos.append(row.serial_no)

			if row.batch_no and not row.serial_no:
				batch_nos.append(row.batch_no)

			if row.serial_no and row.batch_no and self.type_of_transaction == "Outward":
				serial_batches.setdefault(row.serial_no, row.batch_no)

		if serial_nos:
			self.validate_incorrect_serial_nos(serial_nos)

		elif batch_nos:
			self.validate_incorrect_batch_nos(batch_nos)

		if serial_batches:
			self.validate_serial_batch_no(serial_batches)


	def before_insert(self):
		# Stamp each container with the batch it is booked against in this bundle
		if self.has_batch_no:
			for entry in self.entries:
				# custom_container may not exist on Serial and Batch Entry; use .get() to avoid AttributeError
				if entry.get("custom_container"):
					frappe.db.set_value("Container", entry.get("custom_container"), "batch_no", entry.batch_no)
			frappe.db.commit()