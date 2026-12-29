import json
import datetime
import frappe
from frappe import get_doc, get_list, delete_doc, throw, msgprint
from frappe.utils import flt
from erpnext.stock.doctype.serial_no.serial_no import (
	get_serial_nos
)
from container.container.doctype.purchase_receipt.purchase_receipt import get_auto_container_nos

class FinishedGoodError(frappe.ValidationError):
	pass
class ContainersNotAssigned(Exception):
	pass
class ContainerQtyMismatch(Exception):
	pass

class LessQtyInContainers(Exception):
	pass

work_order_doctype = "Work Order"
material_request_doctype = "Material Request"
container_doctype = "Container"

# Decimal places used when rounding container quantities throughout this module.
precision = 4


@frappe.whitelist()
def get_container_no(item, warehouse, t_warehouse, qty, container_used, uom, work_order):
	"""Pick containers for a transfer row: first those already at the target warehouse, then from the source."""
	container_used = json.loads(container_used)
	used = [each for val in container_used for each in val] if container_used else []

	complete_reserved_at_target = 1
	container_data = {"complete_reserved_at_target" :complete_reserved_at_target}
	qty_in_bom_uom =[]

	item_doc = frappe.get_doc("Item", item)
	container_data['scrap_qty']=item_doc.ignore_scrap_qty
	if item_doc.is_containerized == 1:
		uom_list = frappe.db.get_all("UOM Conversion Detail", filters={'parenttype': 'Item', 'parent': item, 'uom': uom}, fields={'*'})
		stock_qty = flt(qty) / flt(uom_list[0].conversion_factor)
		required_qty = stock_qty
		
		#check qty with the container primary qty
		get_uom_c_factor = get_conversion_factor(item, uom)

		if not get_uom_c_factor:
			frappe.throw("Conversion factor not available for the uom " + uom)

		#required qty in primary qty
		required_qty_in_primary_uom = stock_qty * get_uom_c_factor
		primary_qty = required_qty_in_primary_uom

		#get the target warehouse containers
		query = get_containers(item, t_warehouse, item_doc.ignore_scrap_qty)

		if query:
			#Target
			#if the containers avilable at target warehouse
			#set this containers in reserved stock item table
			minimal_expiry_containers = get_minimal_expiry_containers(item, query)
			container_data['target'],required_qty_in_primary_uom = pick_container(query, required_qty_in_primary_uom, used, minimal_expiry_containers)
			p_qty = container_data['target']['primary_available_qty']
			if required_qty != primary_qty:
				for q in p_qty:
					qty_in_bom_uom.append(q/get_uom_c_factor)
			else:
				qty_in_bom_uom = p_qty
			container_data['target']['qty_in_bom_uom'] = qty_in_bom_uom
			container_data['target']['s_warehouse'] = t_warehouse
			#source and target are same because this container already there at target warehouse
			container_data['target']['t_warehouse'] = t_warehouse

		if required_qty_in_primary_uom > 0:
			#Source
			container_data['complete_reserved_at_target'] = 0
			if 'target' in container_data.keys():
				container_data['partially_reserved'] = 1
			#get the source warehouse containers
			query = get_containers(item, warehouse, item_doc.ignore_scrap_qty)

			#check the required qty available in containers
			qty_check = sum(value.primary_available_qty for value in query)

			if required_qty_in_primary_uom > qty_check:
				frappe.throw(f"Stock qty is exceeded for Item {item} in warehouse {warehouse}. Expected: {stock_qty}, available is less than that")

			minimal_expiry_containers = get_minimal_expiry_containers(item, query)
			container_data['source'], _ = pick_container(query, required_qty_in_primary_uom, used, minimal_expiry_containers)
			qty_in_bom_uom =[]
			p_qty = container_data['source']['primary_available_qty']
			if required_qty != primary_qty:
				for q in p_qty:
					qty_in_bom_uom.append(q/get_uom_c_factor)
			else:
				qty_in_bom_uom = p_qty
			container_data['source']['qty_in_bom_uom'] = qty_in_bom_uom
			container_data['source']['s_warehouse'] = warehouse
			#source and target are same
			container_data['source']['t_warehouse'] = t_warehouse

	return container_data

def get_conversion_factor(item, uom):
	return frappe.db.get_value("UOM Conversion Detail", {'parenttype':'Item','parent':item,'uom':uom}, "conversion_factor")

def pick_container(query,required_qty_in_primary_uom,used,minimal_expiry_containers):
	"""Greedily take containers (FIFO) until the required qty is covered; returns (details_dict, qty_still_required)."""
	container_no,primary_available_qty,primary_available_qty_used = [],[],[]
	remaining_qty =" "
	
	for data in query:
		if data.name not in used and data.name not in minimal_expiry_containers:
			available_qty = flt(data.primary_available_qty,4)
			if  available_qty < required_qty_in_primary_uom:
				#full qty reserved containers
				container_no.append(data.name)
				primary_available_qty.append(available_qty)
				required_qty_in_primary_uom = flt(required_qty_in_primary_uom - available_qty,4)
				#appending full container qty
				primary_available_qty_used.append(flt(available_qty,4))

			elif available_qty >= required_qty_in_primary_uom:
				container_no.append(data.name)
				# remaining_qty format is "<container>:<qty left after this pick>"
				remaining_qty=str(data.name) + ":" + str(flt(available_qty-required_qty_in_primary_uom,4))
				primary_available_qty.append(available_qty)
				primary_available_qty_used.append(flt(required_qty_in_primary_uom,4))
				#set required_qty to 0 then break the loop 
				#don't modify this line
				required_qty_in_primary_uom = 0
				break     
	
	all_dict={
    'container_no': container_no,
    'primary_available_qty': primary_available_qty,
    'primary_available_qty_used': primary_available_qty_used,
    'remaining_qty': remaining_qty,
    'required_qty_in_primary_uom': required_qty_in_primary_uom,
	}	


	return all_dict, required_qty_in_primary_uom

def get_containers(item, warehouse, ignore_scrap_qty=0):
	"""Active containers of an item in a warehouse; returns [] if the query fails."""
	try:
		if ignore_scrap_qty:
			#ignore 0.1 kg of container
			ignore_scrap_qty = 0.1

			query = frappe.db.sql("""
				SELECT name, (primary_available_qty - 0.1) as primary_available_qty, expiry_date
				FROM `tabContainer`
				WHERE item_code = '{}' AND warehouse = '{}' AND status = "Active" AND primary_available_qty > {}
				ORDER BY creation
			""".format(item, warehouse, ignore_scrap_qty), as_dict=True)
		else:
			ignore_scrap_qty = 0

			query = frappe.db.sql("""
				SELECT name, primary_available_qty, expiry_date
				FROM `tabContainer`
				WHERE item_code = '{}' AND warehouse = '{}' AND status = "Active" AND primary_available_qty > {}
				ORDER BY creation
			""".format(item, warehouse, ignore_scrap_qty), as_dict=True)

	except Exception as e:
		frappe.log_error(f"Error executing SQL query: {str(e)}")
		query = []

	return query

def get_minimal_expiry_containers(item, query):
    """Names of containers expiring sooner than the Item Group's min_days; these must not be picked."""
    containers_with_minimal_expiry = []
    item_doc = frappe.get_doc("Item", item)
    minimal_days = frappe.db.get_value("Item Group", item_doc.item_group, "min_days")
    # FIXME: raises TypeError on `days < minimal_days` when Item Group.min_days is not set (None).

    for date in query:
        if date.expiry_date:
            days = get_days_diff(date.expiry_date)
            if days < minimal_days:
                containers_with_minimal_expiry.append(date.name)

    return containers_with_minimal_expiry

def get_days_diff(date):
    today = datetime.datetime.today()
    diff = date - today
    return diff.days

def reserve_once(item_doc, work_order):
    """Containers of the item already reserved (is_reserved=1) for a different Work Order."""
    reserved_containers = []
    
    if item_doc:
        reserved_containers = frappe.db.sql("""
            SELECT sd.parent
            FROM `tabContainer` c, `tabStock Details` sd
            WHERE c.name = sd.parent AND c.item_code = %s AND c.status NOT IN ("Inactive", "Expired" ,"Used") 
            AND sd.is_reserved = 1 AND sd.work_order NOT IN (%s)
            ORDER BY c.creation
        """, (item_doc.name, work_order), as_list=True)

        if reserved_containers:
            containers = used_containers(reserved_containers)
            return containers

    return reserved_containers


def used_containers(container_used):
    return [each for val in container_used for each in val]

@frappe.whitelist()
def get_item_container_no(item, warehouse, qty, work_order, container_used, uom):
	"""Pick the containers already reserved for the Work Order in a warehouse to consume in a Manufacture entry."""
	if isinstance(container_used, str):
		container_used = json.loads(container_used)
		
	used = [each for val in container_used for each in val] if container_used else []
	has_partially_reserved = partially_reserved()
	remaining_qty = ""
	item_doc = frappe.get_doc("Item", item)
	if item_doc.ignore_scrap_qty == True:
		scrap_qty = 0.1
	else:
		scrap_qty = 0

	if item_doc.is_containerized == 1:
		uom_list = frappe.db.get_all("UOM Conversion Detail", filters={'parenttype': 'Item', 'parent': item, 'uom': uom}, fields={'*'})
		stock_qty = flt((flt(qty,precision) / flt(uom_list[0].conversion_factor)), precision)

		if stock_qty:
			if has_partially_reserved:
				query = frappe.db.sql("""
					SELECT sd.parent, c.primary_available_qty, sd.reserved_qty
					FROM `tabContainer` c, `tabStock Details` sd
					WHERE c.name = sd.parent AND c.item_code = %s AND sd.warehouse = %s
					AND c.status NOT IN ("Inactive", "Expired") AND sd.reserved_qty > 0 AND sd.work_order = %s
					ORDER BY c.creation
				""", (item, warehouse, work_order), as_dict=True
				)

			else:
				query = frappe.db.sql("""
					SELECT sd.parent, c.primary_available_qty, sd.is_reserved
					FROM `tabContainer` c, `tabStock Details` sd
					WHERE c.name = sd.parent AND c.item_code = %s AND c.actual_container_qty > 0 AND sd.warehouse = %s
					AND c.status NOT IN ("Inactive", "Expired") AND sd.is_reserved = 1 AND sd.work_order = %s
					ORDER BY c.creation
				""", (item, warehouse, work_order), as_dict=True
				)

			if query:
				container_no, reserved_qty, reserved_qty_used = [], [], []
				required_qty = flt(stock_qty, precision)

				for data in query:
					if data.parent not in used:
						if not has_partially_reserved:
							if flt(data.primary_available_qty, precision) < required_qty:

								#here full container qty is used
								container_no.append(data.parent)
								required_qty = required_qty - flt(data.primary_available_qty, precision)
								reserved_qty.append(data.primary_available_qty)
								reserved_qty_used.append(flt(data.primary_available_qty, precision))

							elif flt(data.primary_available_qty, precision) >= required_qty:
								container_no.append(data.parent)
								reserved_qty.append(data.primary_available_qty)
								reserved_qty_used.append(flt(required_qty, precision))
								remaining_qty = f"{data.parent}:{flt(data.primary_available_qty - required_qty, precision)}"

								break

						else:
							if flt(data.reserved_qty, precision) < required_qty:
								container_no.append(data.parent)
								reserved_qty.append(data.reserved_qty)
								reserved_qty_used.append(flt(data.reserved_qty, precision))  # container qty used
								required_qty -= flt(data.reserved_qty, precision)  # reduce remaining needed qty
								remaining_qty = f"{data.parent}:{flt(flt(data.reserved_qty, precision) - required_qty, precision)}"

							elif flt(data.reserved_qty, precision) >= required_qty:
								container_no.append(data.parent)
								reserved_qty.append(data.reserved_qty)
								reserved_qty_used.append(flt(required_qty, precision))  # only what's still needed
								remaining_qty = f"{data.parent}:{flt(flt(data.reserved_qty, precision) - required_qty, precision)}"
								required_qty = 0
								break

				return container_no, reserved_qty, remaining_qty, reserved_qty_used

	else:
		return False


def before_submit(doc, method):
    """Stock Entry before_submit: for Manufacture, ensure raw material rows have containers with enough qty."""
    try:
		#check if assigned containers have sufficient qty
        if doc.stock_entry_type == "Manufacture":
            for item in doc.items:
                item_doc = frappe.get_doc("Item", item.item_code)
                
                if item.is_finished_item != 1:
                    container_no = item.containers

                    if not container_no and item_doc.is_containerized:
                        raise ContainersNotAssigned(f'Please set appropriate containers for item at row {item.idx}')
                    elif item_doc.is_containerized:
                        available_qty = [flt(value, precision) for value in str(item.available_qty).split(',') if value]
                        total_available_qty = sum(available_qty)

                        if flt(item.required_qty, 3) > flt(total_available_qty, 3):
                            raise LessQtyInContainers(f'Assigned containers have less quantity than required quantity at row {item.idx}')

                        # Every container on the row must be consumed by the row qty. If the row qty is
                        # lower than the qty planned per container, the balance silently stays in stock.
                        if doc.work_order and item.available_qty_use and partially_reserved():
                            qty_to_use = sum(flt(value, precision) for value in str(item.available_qty_use).split(',') if value.strip())
                            row_stock_qty = flt(item.transfer_qty, precision)
                            if abs(row_stock_qty - qty_to_use) > 0.01:
                                raise ContainerQtyMismatch(
                                    f'Row {item.idx} ({item.item_code}, {item.s_warehouse}): qty {row_stock_qty} {item.stock_uom} '
                                    f'does not match the {flt(qty_to_use, precision)} {item.stock_uom} assigned on containers {item.containers.rstrip(",")}. '
                                    'Every assigned container must be consumed; please refresh the items or correct the qty.'
                                )

    except (ContainersNotAssigned, LessQtyInContainers, ContainerQtyMismatch) as e:
        frappe.throw(str(e))


def set_containers_status(doc, method):
	"""Stock Entry on_submit: reserve containers for the Work Order (transfer) or consume them (Manufacture)."""
	# update details in assigned container document
	comment = "<b>Stock Reserved Successfully</b><br>Assigned Containers:<br>"
	reserve_qty_str = ""
	has_partially_reserved = partially_reserved()

	if doc.stock_entry_type == "Material Transfer for Manufacture" and doc.once_reserved != 1:
		for item in doc.items:
			item_doc = frappe.get_doc("Item", item.item_code)

			if item_doc.is_containerized == 1:
				# FIXME: here and in similar messages below, `+ item.idx` concatenates str and int and raises TypeError instead of throwing.
				try:
					qty_assigned = item.available_qty_use.split(",")
				except Exception as e:
					frappe.throw("Not properly updated available qty use for the item " + item.item_code +" at row " + item.idx)
				container_nos = get_serial_nos(item.containers)

				for index, cno in enumerate(container_nos):
					container_doc = frappe.get_doc(container_doctype, cno)
					stock_detail_doc = frappe.db.get_value('Stock Details', {'parent': container_doc.name, 'work_order': doc.work_order}, 'name')

					container_doc.db_set('warehouse', item.t_warehouse)

					try:
						if stock_detail_doc:
							stock_detail_doc = frappe.get_doc("Stock Details", stock_detail_doc)
							if has_partially_reserved:
								# FIXME: precedence bug - parses as `reserved_qty or (0 + qty)`, so the newly assigned qty is not added to an existing reservation.
								reserved_qty = stock_detail_doc.reserved_qty or 0 + flt(qty_assigned[index], precision)
								stock_detail_doc.db_set('reserved_qty', reserved_qty)
								used_qty=container_doc.primary_available_qty - reserved_qty
								if used_qty<=0:
									used_qty=0
								container_doc.db_set("primary_available_qty", used_qty)
								reserve_qty_str = "  Reserved Qty : " + str(flt(qty_assigned[index], precision))

							else:
								stock_detail_doc.db_set('is_reserved', 1)
						else:
							container_doc.append('stock_details', {
								'work_order': doc.work_order,
								'stock_entry': doc.name,
								'warehouse': item.t_warehouse,
								'consumed_qty': 0
							})

							if has_partially_reserved:
								reserved_qty = flt(qty_assigned[index], precision)
								container_doc.stock_details[-1].reserved_qty = reserved_qty
								used_qty=container_doc.primary_available_qty - reserved_qty
								if used_qty<=0:
									used_qty=0
								container_doc.db_set("primary_available_qty", used_qty)
								reserve_qty_str = "  Reserved Qty : " + str(reserved_qty)

							else:
								container_doc.stock_details[-1].is_reserved = 1

						container_doc.save(ignore_permissions=True)

					except Exception as e:
						frappe.db.rollback()
						frappe.log_error("An error occurred: {}".format(str(e)))
						frappe.throw("An error occurred, While updating containers.For more info check the Error Log")

					comment += f"{item.t_warehouse} : <a href='/app/container/{container_doc.name}'>{container_doc.name}</a>" + str(reserve_qty_str) + "<br>"
					frappe.db.commit()

				# FIXME: once_reserved is only set in memory (on_submit, no db_set), so it is never persisted.
				doc.once_reserved = 1
		# reserved items are the ones which are present at the location and not required to be transfered
		for item in doc.reserved_items:
			item_doc = frappe.get_doc("Item", item.item_code)

			if item_doc.is_containerized == 1:
				try:
					qty_assigned = item.available_qty_use.split(",")
				except Exception as e:
					frappe.throw("Not properly updated available qty use for the item " + item.item_code +" at row " + item.idx)
				container_nos = get_serial_nos(item.containers)

				for index, cno in enumerate(container_nos):
					container_doc = frappe.get_doc(container_doctype, cno)
					stock_detail_doc = frappe.db.get_value('Stock Details', {'parent': container_doc.name, 'work_order': doc.work_order}, 'name')

					container_doc.db_set('warehouse', item.t_warehouse)

					try:
						if stock_detail_doc:
							stock_detail_doc = frappe.get_doc("Stock Details", stock_detail_doc)
							if has_partially_reserved:
								# FIXME: precedence bug - parses as `reserved_qty or (0 + qty)`, so the newly assigned qty is not added to an existing reservation.
								reserved_qty = stock_detail_doc.reserved_qty or 0 + flt(qty_assigned[index], precision)
								stock_detail_doc.db_set('reserved_qty', reserved_qty)
								primary_available = container_doc.primary_available_qty - reserved_qty
								if primary_available!=0 and primary_available < 0.01:
									primary_available = 0
								container_doc.db_set("primary_available_qty", primary_available)
								reserve_qty_str = "  Reserved Qty : " + str(flt(qty_assigned[index], precision))

							else:
								stock_detail_doc.db_set('is_reserved', 1)
						else:
							container_doc.append('stock_details', {
								'work_order': doc.work_order,
								'stock_entry': doc.name,
								'warehouse': item.t_warehouse,
								'consumed_qty': 0
							})

							if has_partially_reserved:
									reserved_qty = flt(qty_assigned[index], precision)
									container_doc.stock_details[-1].reserved_qty = reserved_qty
									primary_available = container_doc.primary_available_qty - reserved_qty
									if primary_available!=0 and primary_available < 0.01:
										primary_available = 0
									container_doc.db_set("primary_available_qty", primary_available)
									reserve_qty_str = "  Reserved Qty : " + str(reserved_qty)


							else:
								container_doc.stock_details[-1].is_reserved = 1

						container_doc.save(ignore_permissions=True)

					except Exception as e:
						frappe.db.rollback()
						frappe.log_error("An error occurred: {}".format(str(e)))
						frappe.throw("An error occurred, While updating containers.For more info check the Error Log")

					comment += f"{item.t_warehouse} : <a href='/app/container/{container_doc.name}'>{container_doc.name}</a>" + str(reserve_qty_str) + "<br>"
					frappe.db.commit()

		doc.add_comment('Comment', comment)


	if doc.stock_entry_type == "Manufacture" and not doc.system_generated:
		if doc.work_order:
			for item in doc.items:
				try:
					if item.is_finished_item == 1:
						continue

					required_qty = flt(item.transfer_qty)
					item_doc = frappe.get_doc("Item", item.item_code)

					if item_doc.is_containerized == 1:

						# Extract the container list and qty list
						container_no_list = (item.containers or "").split(",")
						reserved_qty_list = str(item.available_qty_use or "").split(",")

						if not container_no_list:
							frappe.throw(f"Please set container for item at row {item.idx}")

						# Scrap buffer logic
						scrap_buffer = 0.1 if item_doc.ignore_scrap_qty else 0.0

						# Loop each container linked in item row
						for idx in range(len(container_no_list)):
							container_name = container_no_list[idx]
							if not container_name:
								continue

							# Fetch actual reserved qty for this WO
							stock_detail = frappe.db.get_value(
								"Stock Details",
								{
									"parent": container_name,
									"work_order": doc.work_order
								},
								["name", "reserved_qty", "consumed_qty"],
								as_dict=True
							)

							# No record for this WO → Skip
							if not stock_detail:
								continue

							# Reserved qty ONLY for this work order
							qty_reserved = flt(stock_detail.reserved_qty or 0, precision)

							# Nothing to deduct
							if qty_reserved <= 0:
								continue

							# This is the qty to move from reserved → consumed
							qty_to_use = min(qty_reserved, required_qty)

							# Update Stock Details for this row only
							frappe.db.set_value("Stock Details", stock_detail.name, {
								"reserved_qty": qty_reserved - qty_to_use,
								"consumed_qty": flt(stock_detail.consumed_qty or 0) + qty_to_use
							})

							# Update Container actual qty
							container_doc = frappe.get_doc(container_doctype, container_name)
							new_actual_qty = flt(container_doc.actual_container_qty, precision) - qty_to_use

							# Apply scrap buffer logic
							if scrap_buffer > 0 and new_actual_qty < scrap_buffer:
								new_actual_qty = scrap_buffer
							elif scrap_buffer == 0 and new_actual_qty < 0:
								new_actual_qty = 0

							container_doc.db_set('actual_container_qty', new_actual_qty)
							container_doc.db_set('consumption_status', "Partially Consumed")
							container_doc.add_comment('Comment', f"Consumed {qty_to_use} for Stock Entry: {doc.name}")

							required_qty -= qty_to_use
							if required_qty <= 0.0001:
								break

						# Final status update for each container
						for container_name in container_no_list:
							if not container_name:
								continue

							container_doc = frappe.get_doc(container_doctype, container_name)

							total_consumed = frappe.db.sql("""
								SELECT SUM(consumed_qty)
								FROM `tabStock Details`
								WHERE parent = %s
							""", container_doc.name)[0][0] or 0

							# Fully consumed
							if flt(total_consumed, precision) >= flt(container_doc.initial_qty, precision) - scrap_buffer:
								container_doc.db_set("consumption_status", "Consumed")

							# If actual qty is fully gone
							if flt(container_doc.actual_container_qty, precision) <= scrap_buffer:
								container_doc.db_set("status", "Active")
								container_doc.db_set("consumption_status", "Consumed")

				except Exception as e:
					frappe.db.rollback()
					frappe.log_error("An error occurred: {}".format(str(e)))
					frappe.throw("Error while consuming container. Check Error Log.")

			frappe.db.commit()

	if doc.stock_entry_type == "Manufacture" and not doc.system_generated and not doc.work_order:
		for item in doc.items:
			if item.is_finished_item != 1:
				container_no_list = item.containers.split("\n") if item.containers else []

				for container_no in container_no_list:
					if container_no:
						container_doc = frappe.get_doc(container_doctype, container_no)
						container_doc.db_set('primary_available_qty', container_doc.primary_available_qty - item.qty)
						container_doc.add_comment('Comment', f"Used qty: {flt(item.qty, 4)} for transaction with Stock Entry: {doc.name}")
						frappe.db.commit()

				if not container_no_list:
					throw('Please set appropriate container for item at row ' + str(item.idx))


def validate(doc,method):
	"""Stock Entry validate: assign pick-list containers, check container warehouses/reservations and set row qty from containers."""
	try:
		add_containers_before_save_pl(doc)
		if doc.stock_entry_type=="Material Transfer for Manufacture" or (doc.stock_entry_type=="Material Transfer" and not doc.pick_list):
			for item in doc.items:
				item_doc=frappe.get_doc("Item",item.item_code)
				if item.is_finished_item!=1 and item_doc.is_containerized==1:
					containers=item.containers
					if not containers:
						raise ContainersNotAssigned('Please set appropriate container for item at row '+str(item.idx))
					elif containers[-1] in [","]:
						# containers is comma-separated with a trailing comma
						containers=containers[:-1]
					containers=containers.split(",")
					for cont in containers:
						container_doc=frappe.get_doc("Container",cont)
						if container_doc.warehouse !=item.s_warehouse:
							frappe.throw('Source warehouse not matching with selected container warehouse at row '+str(item.idx)+',please check in container :'+"<a href='/app/container/"+cont+"'>"+cont+"</a><br>")
						if doc.stock_entry_type=="Material Transfer":
							stock_reserved_details=frappe.db.get_all("Stock Details",filters={'parent': cont,'reserved_qty':['>',0]},fields={'name'})
							if len(stock_reserved_details) > 0:
								frappe.throw("The container "+"<a href='/app/container/"+cont+"'>"+cont+"</a>" + " is reserved,so you can't transfer it.")
		if doc.stock_entry_type!="Material Transfer for Manufacture" and doc.stock_entry_type!="Manufacture":
			#fetch the qty based on the container selected
			for item in doc.items:
				if frappe.db.get_value("Item", {'name':item.item_code}, "is_containerized")==1:
					if item.containers:
						containers=(item.containers).split(",")
						total_qty=0
						for container in containers:
							if container!="":
								qty=frappe.db.get_value("Container", {'name':container}, "primary_available_qty")
								total_qty=total_qty+qty
						item.uom=frappe.db.get_value("Item", {'name':item.item_code}, "stock_uom")
						item.qty=total_qty
						item.transfer_qty=total_qty

	except ContainersNotAssigned as e:
		frappe.throw(str(e))
  
  
	if doc.stock_entry_type == "Manufacture":
		for item in doc.items:
			if not item.is_finished_item:
				item.t_warehouse = None
	
	

def on_cancel(doc, method):
	"""Stock Entry on_cancel: release container reservations / revert consumption and refresh the Work Order."""
	comment = ""
	# remove all the reservations from containers for transfer documents and consumed qty from Manufacture documents
	try:
		has_partially_reserved = partially_reserved()

		if doc.stock_entry_type == "Material Transfer for Manufacture":
			comment = "Released Containers:<br>"
			for item in doc.items:
				if item.containers:
					item_doc = get_doc("Item", item.item_code)
					

					if item_doc.is_containerized == 1:
						try:
							qty_assigned = item.available_qty_use.split(",")
						except Exception as e:
							frappe.throw("Not properly updated available qty use for the item " + item.item_code +" at row " + item.idx)
						container_nos = get_serial_nos(item.containers)

						for index,cno in enumerate(container_nos):
							container_doc = get_doc(container_doctype, cno)
							stock_detail_doc=frappe.db.get_value('Stock Details',{'parent':container_doc.name,'work_order': doc.work_order},'name')
							
							try:
								if stock_detail_doc:
									stock_detail_doc=frappe.get_doc("Stock Details",stock_detail_doc)

									if has_partially_reserved:
										#check if any other workorder is received in this serial no
										other_reserved_stock_details=frappe.db.get_all("Stock Details",filters={'parent':container_doc.name,'reserved_qty':['>',1],'work_order': ['!=',doc.work_order],'warehouse': ['!=',item.s_warehouse]},fields={'*'})

										reserved_qty = flt(stock_detail_doc.reserved_qty, precision) - flt(qty_assigned[index], precision)

										if reserved_qty < 0:
											reserved_qty = 0

										#if still some partial qty is reserved or some workorder is reserved do not allow cancellation as caused stock issue
										if reserved_qty > 1 or len(other_reserved_stock_details) > 1:
											frappe.throw('This container is reserved for some other Work Order. Either unreserve or cancel the other Work Order')
											frappe.db.rollback()

										# FIXME: adds back the full reserved_qty, not just the portion cancelled (qty_assigned[index]).
										primary_available_qty = container_doc.primary_available_qty + flt(stock_detail_doc.reserved_qty, precision)
										container_doc.db_set('primary_available_qty', primary_available_qty)
										if primary_available_qty > 0.1:
											container_doc.db_set('status', "Active")
										stock_detail_doc.db_set('reserved_qty',reserved_qty)
										
									else:     
										stock_detail_doc.db_set('is_reserved', 0)

								if not stock_detail_doc.is_reserved  and stock_detail_doc.reserved_qty == 0 and stock_detail_doc.consumed_qty == 0:
									delete_doc("Stock Details", stock_detail_doc.name)
									frappe.db.commit()

								container_doc.db_set('warehouse', item.s_warehouse)
								container_doc.save(ignore_permissions=True)
								frappe.db.commit()
								comment += f"{item.t_warehouse} : {cno}<br>"

							except Exception as e:
								frappe.db.rollback()
								frappe.log_error("An error occurred: {}".format(str(e)))
								frappe.throw("An error occurred, while canceling stock entry .For more info check the Error Log")

			for item in doc.reserved_items:
				if item.containers:
					item_doc = get_doc("Item", item.item_code)

					if item_doc.is_containerized == 1:
						try:
							qty_assigned = item.available_qty_use.split(",")
						except Exception as e:
							frappe.throw("Not properly updated available qty use for the reserved item " + item.item_code +" at row " + item.idx)
						container_nos = get_serial_nos(item.containers)

						for index,cno in enumerate(container_nos):
							container_doc = get_doc(container_doctype, cno)
							stock_detail_doc=frappe.db.get_value('Stock Details',{'parent':container_doc.name,'work_order': doc.work_order},'name')
							
							try:
								if stock_detail_doc:
									stock_detail_doc=frappe.get_doc("Stock Details",stock_detail_doc)

									if has_partially_reserved:
										#check if any other workorder is received in this serial no
										other_reserved_stock_details=frappe.db.get_all("Stock Details",filters={'parent':container_doc.name,'reserved_qty':['>',1]},fields={'*'})

										reserved_qty = flt(stock_detail_doc.reserved_qty, precision) - flt(qty_assigned[index], precision)

										if reserved_qty < 0:
											reserved_qty = 0

										#if still some partial qty is reserved or some workorder is reserved do not allow cancellation as caused stock issue
										if reserved_qty > 1 or len(other_reserved_stock_details) > 1:
											frappe.throw('This container is reserved for some other Work Order. Either unreserve or cancel the other Work Order')
											frappe.db.rollback()

										# FIXME: adds back the full reserved_qty, not just the portion cancelled (qty_assigned[index]).
										primary_available_qty = container_doc.primary_available_qty + flt(stock_detail_doc.reserved_qty, precision)
										container_doc.db_set('primary_available_qty', primary_available_qty)
										stock_detail_doc.db_set('reserved_qty',reserved_qty)
										
									else:     
										stock_detail_doc.db_set('is_reserved', 0)

								if not stock_detail_doc.is_reserved and stock_detail_doc.reserved_qty == 0 and stock_detail_doc.consumed_qty == 0:
									delete_doc("Stock Details", stock_detail_doc.name)
									frappe.db.commit()

								container_doc.db_set('warehouse', item.s_warehouse)
								container_doc.save(ignore_permissions=True)
								frappe.db.commit()
								comment += f"{item.t_warehouse} : {cno}<br>"

							except Exception as e:
								frappe.db.rollback()
								frappe.log_error("An error occurred: {}".format(str(e)))
								frappe.throw("An error occurred, while canceling stock entry .For more info check the Error Log")


			doc.add_comment('Comment', comment)

		if doc.stock_entry_type == "Manufacture":
			for item in doc.items:
				item_doc = get_doc("Item", item.item_code)
				if item.is_finished_item != 1 and item_doc.is_containerized == 1:
						container_no_list = get_serial_nos(item.containers)
						secondary_uom_conversion, primary_uom_conversion = get_uom_conversion(item)

						try:
							reserved_qty=item.available_qty_use.split(",")
						except Exception as e:
							frappe.throw("Not properly updated available qty use for the reserved item " + item.item_code +" at row " + item.idx)


						for i, container_no in enumerate(container_no_list):
							if container_no and reserved_qty[i]:
								stock_qty = flt(reserved_qty[i], precision) * primary_uom_conversion
								secondary_uom_qty = stock_qty * secondary_uom_conversion

								container_doc = get_doc(container_doctype, container_no)
								stock_detail_doc = frappe.db.get_value('Stock Details', {'parent': container_doc.name, 'work_order': doc.work_order}, 'name')

								if stock_detail_doc:
									stock_detail_doc = get_doc("Stock Details", stock_detail_doc)

									if has_partially_reserved:
										consumed_qty = flt(stock_detail_doc.consumed_qty, precision)
										qty_to_revert = min(consumed_qty, flt(reserved_qty[i], precision))

										stock_detail_doc.db_set('consumed_qty', consumed_qty - qty_to_revert)
										stock_detail_doc.db_set('reserved_qty', flt(stock_detail_doc.reserved_qty) + qty_to_revert)

										new_actual_qty = container_doc.actual_container_qty + qty_to_revert
										container_doc.db_set('actual_container_qty', new_actual_qty)
										if new_actual_qty > 0:
											container_doc.db_set('status', 'Active')

										container_doc.db_set('consumption_status', "")

										container_doc.add_comment(
											'Comment',
											f"Reverted {qty_to_revert} from consumed to reserved on cancellation of Stock Entry: {doc.name}"
										)

										frappe.db.commit()
									else:
										#for ntpt manufacturing cancle entry is on hold
										pass

				else:
					fg_containers = get_list("Container",filters={"purchase_document_no": item.parent, "fg_item": 1},fields=['name'])

					if fg_containers:
						cont = ""
						for fg_cont in fg_containers:
							created_container_doc = get_doc(container_doctype, fg_cont.name)
							created_container_doc.db_set("primary_available_qty", 0)
							created_container_doc.db_set("secondary_available_qty", 0)
							created_container_doc.db_set("actual_container_qty", 0)
							created_container_doc.db_set("status", "Inactive")
							cont += fg_cont.name + "\n"
							frappe.db.commit()

						comment = f"Set the inactive status for these containers: {cont}"
						msgprint(comment)

			doc.add_comment('Comment', comment)

		if doc.stock_entry_type == "Material Transfer":
			container_nos = []

			for item in doc.items:
				if item.containers:
					container_nos.extend(get_serial_nos(item.containers))

			for container_no in container_nos:
				container_no_doc = get_doc(container_doctype, container_no)
				# FIXME: `item` is the leftover loop variable, so every container gets the last row's s_warehouse.
				container_no_doc.db_set('warehouse', item.s_warehouse)
				frappe.db.commit()
		#update Work Orders with the reserved and consumed container data
		if doc.work_order:
			delete_reserved_containers(doc.work_order)
			update_reserved_containers(doc.work_order)
	except Exception as e:
		frappe.db.rollback()
		frappe.log_error("An error occurred: {}".format(str(e)))
		frappe.throw("An error occurred, while canceling stock entry .For more info check the Error Log")

	

def get_uom_conversion(item):
	"""Return (secondary, primary) UOM conversion factors of the row's item; throws if either is missing."""
	secondary_uom_list=frappe.db.get_all("UOM Conversion Detail",filters={'parenttype':'Item','parent':item.item_code,'uom_type':'Secondary UOM'},fields={'*'})
	if secondary_uom_list:
		secondary_uom_conversion=secondary_uom_list[0]['conversion_factor']
	else:
		frappe.throw("Secondary UOM not found,Please specify secondary uom in item master")

	primary_uom_list=frappe.db.get_all("UOM Conversion Detail",filters={'parenttype':'Item','parent':item.item_code,'uom_type':'Primary UOM'},fields={'*'})
	if primary_uom_list:
		primary_uom_conversion=primary_uom_list[0]['conversion_factor']
	else:
		frappe.throw("Primary UOM not found,Please specify primary uom in item master")
		
	return secondary_uom_conversion, primary_uom_conversion


@frappe.whitelist()
def get_target_warehouses(operation,work_order,warehouse_list,wip_warehouse,item=None):
	"""Next free workstation input source for machine-loaded items, else the WIP warehouse."""
	operation_list=frappe.db.get_all("Work Order Operation",filters={'parenttype':'Work Order','parent':work_order,'operation':operation},fields={'workstation'})
	if not operation_list:
		return wip_warehouse

	converted=json.loads(warehouse_list)
	workstation_name = operation_list[0].get('workstation')
	if not workstation_name:
		return wip_warehouse

	input_sources=frappe.db.get_all("Input Sources",filters={'parenttype':'Workstation','parent':workstation_name,'w_name':['not in',converted]},fields={'w_name'},order_by="idx")
	workstation=frappe.db.get_value("Workstation",workstation_name,"input_source_enabled")
	item_doc=frappe.get_doc("Item",item)
	if workstation and item_doc.machine_loaded=="Machine Loaded Container":
		if input_sources!=[]:
			individual_warehouse=input_sources[0].w_name
			return individual_warehouse
		else:
			frappe.throw('Unable to assign the Input sources as no sources mentioned at the workstation selected in the Work Order')
			return False
	return wip_warehouse

@frappe.whitelist()
def get_transfer_warehouses_for_item(work_order, item):
	"""Return warehouses (in transfer entry row order) where containers are reserved
	for the given work order and item. Used when building the Manufacture SE to pass
	the correct warehouse to get_item_container_no instead of re-running get_target_warehouses,
	which may resolve to a different machine than the one used during Material Transfer."""
	has_partially_reserved = partially_reserved()
	if has_partially_reserved:
		rows = frappe.db.sql("""
			SELECT sd.warehouse, SUM(sd.reserved_qty) as qty
			FROM `tabContainer` c, `tabStock Details` sd
			WHERE c.name = sd.parent AND c.item_code = %s
			AND c.status NOT IN ("Inactive", "Expired") AND sd.reserved_qty > 0 AND sd.work_order = %s
			GROUP BY sd.warehouse
			ORDER BY (
				SELECT MIN(CONCAT(LPAD(UNIX_TIMESTAMP(se2.creation), 12, '0'), LPAD(sed2.idx, 5, '0')))
				FROM `tabStock Entry Detail` sed2
				JOIN `tabStock Entry` se2 ON se2.name = sed2.parent
				WHERE se2.work_order = %s
				  AND se2.stock_entry_type = 'Material Transfer for Manufacture'
				  AND se2.docstatus = 1
				  AND sed2.t_warehouse = sd.warehouse
				  AND sed2.item_code = %s
			)
		""", (item, work_order, work_order, item), as_dict=True)
	else:
		rows = frappe.db.sql("""
			SELECT sd.warehouse, SUM(c.primary_available_qty) as qty
			FROM `tabContainer` c, `tabStock Details` sd
			WHERE c.name = sd.parent AND c.item_code = %s AND c.primary_available_qty > 0
			AND c.status NOT IN ("Inactive", "Expired") AND sd.is_reserved = 1 AND sd.work_order = %s
			GROUP BY sd.warehouse
			ORDER BY (
				SELECT MIN(CONCAT(LPAD(UNIX_TIMESTAMP(se2.creation), 12, '0'), LPAD(sed2.idx, 5, '0')))
				FROM `tabStock Entry Detail` sed2
				JOIN `tabStock Entry` se2 ON se2.name = sed2.parent
				WHERE se2.work_order = %s
				  AND se2.stock_entry_type = 'Material Transfer for Manufacture'
				  AND se2.docstatus = 1
				  AND sed2.t_warehouse = sd.warehouse
				  AND sed2.item_code = %s
			)
		""", (item, work_order, work_order, item), as_dict=True)
	return [{'warehouse': r.warehouse, 'qty': flt(r.qty, 4)} for r in rows]

@frappe.whitelist()
def get_transfer_item_required_qty(work_order, item_code):
	"""Return [{containers, required_qty}] from ALL submitted Material Transfer for Manufacture
	entries for the given work order and item. Used when building the Manufacture SE to copy
	required_qty per container set directly from the transfer entry."""
	transfer_entries = frappe.get_all(
		"Stock Entry",
		filters={
			"work_order": work_order,
			"stock_entry_type": "Material Transfer for Manufacture",
			"docstatus": 1
		},
		fields=["name"],
		order_by="creation asc"
	)
	if not transfer_entries:
		return []

	result = []
	for entry in transfer_entries:
		rows = frappe.db.get_all(
			"Stock Entry Detail",
			filters={"parent": entry.name, "item_code": item_code},
			fields=["containers", "required_qty"],
			order_by="idx"
		)
		for r in rows:
			if r.containers:
				result.append({
					"containers": (r.containers or "").rstrip(",").strip(),
					"required_qty": flt(r.required_qty, precision)
				})
	return result

# Imported here rather than at the top: work_order.py imports reserve_once from this
# module, so a top-level import would be circular.
from container.container.doctype.work_order.work_order import update_reserved_containers,delete_reserved_containers



def after_submit(doc,method):
	"""Stock Entry on_submit: move containers, refresh Work Order container tables and stamp containers on the SLEs."""
	if doc.stock_entry_type=="Material Receipt":
		container_no_list=frappe.db.get_list(container_doctype,filters={'purchase_document_type':doc.doctype,'purchase_document_no': doc.name},fields={'*'})
		for no in container_no_list:
			container_no_doc=frappe.get_doc(container_doctype,no.name)
			item_doc=frappe.get_doc("Item",no.item_code)
			uom_list=frappe.db.get_list("UOM Conversion Detail",filters={'uom': ['!=',item_doc.stock_uom],'parent': item_doc.item_code},fields={'*'})
			if uom_list!=[]:
				container_no_doc.db_set('primary_available_qty', 1/uom_list[0].conversion_factor)
				container_no_doc.db_set('secondary_uom', uom_list[0].uom)
			container_no_doc.db_set('warehouse',container_no_doc.warehouse)
			frappe.db.commit()
	elif doc.stock_entry_type=="Material Transfer":
		for item in doc.items:
			container_nos = get_serial_nos(item.containers)
			for container_no in container_nos:
				container_no_doc=frappe.get_doc(container_doctype,container_no)
				container_no_doc.db_set('warehouse',item.t_warehouse)
			frappe.db.commit()
	#update Work Orders with the reserved and consumed container data
	if doc.work_order:
		delete_reserved_containers(doc.work_order)
		update_reserved_containers(doc.work_order)
	#update the sle for all the stock entrys
	update_sle(doc)

@frappe.whitelist()
def change_containers(selected_containers,item):
	"""Replace a row's containers with the user's selection; saves saved rows directly, else returns the data."""
	selected_containers=json.loads(selected_containers)
	item=json.loads(item)
	qty_check=0
	for value in selected_containers:
		container_no_doc=frappe.get_doc(container_doctype,value)
		if qty_check<flt(item['required_qty'], precision):
			qty_check+=container_no_doc.primary_available_qty
		else:
			if flt(item['required_qty'], precision)==0:
				frappe.throw("Please mention the required qty.")
			else:
				frappe.throw("Selected containers qty excceding the required qty.")
	if qty_check<item['required_qty']:
		frappe.throw("Selected containers available qty less than required qty.")
	get_data=get_container_data(selected_containers,item['required_qty'])
	transferred_qty=sum([i for i in get_data[2]])
	if get_data:
		stock_entry_detail=frappe.db.get_list("Stock Entry Detail",parent_doctype="Stock Entry")
		if item['name'] in [stock_entry_detail[i]['name'] for i in range(len(stock_entry_detail))]:   #Draft and Notsaved doc also we can change the Containers
			frappe.db.set_value("Stock Entry Detail",item['name'],"containers",get_data[0][0])
			frappe.db.set_value("Stock Entry Detail",item['name'],"available_qty",get_data[0][1])
			frappe.db.set_value("Stock Entry Detail",item['name'],"available_qty_use",get_data[0][2])
			frappe.db.set_value("Stock Entry Detail",item['name'],"remaining_qty",get_data[1])
			frappe.db.set_value("Stock Entry Detail",item['name'],"qty",transferred_qty)
		else:
			get_data=list(get_data)
			get_data.append(transferred_qty)
			return get_data
@frappe.whitelist()        
def get_container_data(selected_containers,qty):
	"""Allocate qty across the selected containers in order; returns (strings, remaining_qty, available qtys)."""
	primary_available_qty=[]
	primary_available_qty_used=[]
	containers=[]
	required_qty=qty
	for container in selected_containers:
		container_doc=frappe.get_doc(container_doctype,container)
		if container_doc.primary_available_qty < required_qty:
			primary_available_qty.append(container_doc.primary_available_qty)
			primary_available_qty_used.append(container_doc.primary_available_qty)
			required_qty-=container_doc.primary_available_qty
			containers.append(container)
		else:
			primary_available_qty.append(container_doc.primary_available_qty)
			primary_available_qty_used.append(flt(required_qty,2))
			remaining_qty=str(container)+":"+str(flt(container_doc.primary_available_qty-required_qty,2))
			containers.append(container)
			break
	# FIXME: remaining_qty is unbound (UnboundLocalError) if the selected containers never cover qty.
	convert_data=convert_container_data_to_str(primary_available_qty,primary_available_qty_used,containers)
	return convert_data,remaining_qty,primary_available_qty

def convert_container_data_to_str(primary_available_qty,primary_available_qty_used,containers):
	"""Join the three parallel lists into comma-separated strings (no trailing comma)."""
	container_list,available_qty,available_qty_used="","",""
	for container in range(len(containers)):
		if containers[-1]!=containers[container]:
			container_list+=containers[container]+","
			available_qty+=str(primary_available_qty[container])+","
			available_qty_used+=str(primary_available_qty_used[container])+","
		else:
			container_list+=containers[container]
			available_qty+=str(primary_available_qty[container])
			available_qty_used+=str(primary_available_qty_used[container])
	return container_list,available_qty,available_qty_used

@frappe.whitelist()  
def assign_containers(item,used,work_order=None):
	"""Auto-assign containers from the row's source warehouse for the row qty."""
	container_no,primary_available_qty,primary_available_qty_used=[],[],[]
	remaining_qty=""
	query=None
	item=json.loads(item)
	item_doc=frappe.get_doc("Item",item["item_code"])
	if item_doc.is_containerized and item_doc.container_number_series:
		if "s_warehouse" in item.keys():
			query=get_containers(item["item_code"],item["s_warehouse"])
		required_qty=item['qty']
		minimal_expiry_containers=get_minimal_expiry_containers(item["item_code"],query)
		if query:
			# FIXME: pick_container returns a 2-tuple (dict, qty), so this 4-way unpack raises ValueError.
			container_no,primary_available_qty,primary_available_qty_used,remaining_qty=pick_container(query,required_qty,used,minimal_expiry_containers)
			transferred_qty=sum([i for i in primary_available_qty]) 
			return container_no,primary_available_qty,remaining_qty,primary_available_qty_used,transferred_qty
		else:
			frappe.msgprint("Not enough containers to assign,Please make sure containers are available for all the items")

@frappe.whitelist()  
def slit_container_and_unreserve_container(self):
	"""After a Manufacture (non partial-reservation mode): unreserve containers once the WO is complete and slit leftovers."""
	has_partially_reserved = partially_reserved()

	if not has_partially_reserved:
		self=json.loads(self)
		if self["stock_entry_type"]=="Manufacture" and self['system_generated'] !=1:
			wo_doc=frappe.get_doc("Work Order",self["work_order"])
			bom_doc=frappe.get_doc("BOM",self["bom_no"])
			if wo_doc.produced_qty>=wo_doc.qty:
				for item in bom_doc.get("items"):
					query= frappe.db.sql("""
							select sd.parent,sd.name
							from `tabContainer` c,`tabStock Details` sd
							where c.name=sd.parent and c.item_code = %s and c.status not in ("Inactive","Expired") and sd.is_reserved=1 and sd.work_order=%s order by c.creation
						""", (item.item_code,wo_doc.name),as_dict=True)
					if query:
						for container in query:
							#unreserve the containers 
							frappe.db.set_value("Stock Details",container.name,"is_reserved",0)
			# slit the raw material containers
			slit_container(self)
		
@frappe.whitelist()
def change_container_qty(data,item_name):
	"""Apply user-edited per-container qtys to a row; saves saved rows directly, else returns the new values."""
	data=json.loads(data)
	available_qty_use=""
	changed_qty=0
	remaining_qty=""
	rem_qty=0
	for qty in data['container_qty_change']:
		if flt(qty['available_qty'], precision) < flt(qty['qty'], precision):
			frappe.throw("Entered Qty was exceeding the available qty in container:"+qty['container_no'])
		available_qty_use+=str(flt(qty['qty'], precision))+","
		changed_qty+=(flt(qty['qty'], precision))
		rem_qty=flt(qty['available_qty'], precision)-flt(qty['qty'], precision)
		remaining_qty+=qty["container_no"]+":"+str(rem_qty)+","
	if available_qty_use:
		stock_entry_detail=frappe.db.get_list("Stock Entry Detail",parent_doctype="Stock Entry")
		if item_name in [stock_entry_detail[i]['name'] for i in range(len(stock_entry_detail))]:   #Draft and Notsaved doc also we can change the containers
			frappe.db.set_value("Stock Entry Detail",item_name,"available_qty_use",available_qty_use)
			frappe.db.set_value("Stock Entry Detail",item_name,"qty",changed_qty)
			frappe.db.set_value("Stock Entry Detail",item_name,"remaining_qty",remaining_qty)
		else:
			return available_qty_use,changed_qty,remaining_qty


@frappe.whitelist()
def slit_container(self):
	"""Move qty left in partly used containers to a new sub container and mark fully used ones as Used."""
	try:
		for item in self['items']:
			item_doc=frappe.get_doc("Item",item['item_code'])
			if item_doc.is_containerized  and item['is_finished_item'] !=1 and self['system_generated'] !=1:
				qty_rem_containers=get_remaining_qty_left_in_container(item)
				all_containers=item['containers']
				if all_containers[-1] in [","]:
					# containers is comma-separated with a trailing comma
					all_containers=all_containers[:-1]
				all_containers=all_containers.split(",")
				for cont in all_containers:
					if cont in qty_rem_containers and qty_rem_containers[cont]>0:
						container_doc=frappe.get_doc("Container",cont)
						if are_floats_equal(qty_rem_containers[cont], container_doc.primary_available_qty) and container_doc.primary_available_qty>0:
							# create a sub conatiner,copy the data from parent container
							comment,slitted_container=create_sub_containers(self,cont)
							if comment and slitted_container:
								container_doc.append("slitted_details",{
										'item_code':item['item_code'],
										'container':slitted_container,
										'qty_each':container_doc.primary_available_qty,
									})
								container_doc.db_set("slitted_container",1)
								container_doc.db_set("primary_available_qty",0)
								container_doc.db_set("secondary_available_qty",0)
								container_doc.save(ignore_permissions=True)
								frappe.db.commit()
					else:
						used_container_doc=frappe.get_doc("Container",cont)
						if used_container_doc.primary_available_qty==0:
							used_container_doc.db_set("status","Used")
							frappe.db.commit()
	except Exception as e:
		frappe.db.rollback()
		frappe.log_error("An error occurred while slitting of container: {}".format(str(e)))

def get_remaining_qty_left_in_container(item):
	"""Parse the row's remaining_qty string "cont1:qty,cont2:qty," into {container: qty}."""
	rem_container={}
	containers=item["remaining_qty"]
	if containers:
		if containers[-1] in [","]:
			#last comma should not consider
			containers=containers[:-1]
		if "," in containers: 
			parts=containers.split(",")
		else:
			parts=[containers]
		for pair in parts:
			key, value = pair.split(':')
			rem_container[key]=flt(value, precision)
	return rem_container

def create_sub_containers(self,parent_container):
	"""Create one sub container holding the parent's available qty; returns (comment_html, sub_container_name)."""
	comment=""
	slitted_container=''
	parent_container_doc=frappe.get_doc("Container",parent_container)
	item_doc=frappe.get_doc("Item",parent_container_doc.item_code)
	secondary_uom_cf=frappe.db.get_value("UOM Conversion Detail",{"parent":item_doc.item_code,"uom_type":"Secondary UOM"},"conversion_factor")
	#we should concat the same sting here as well mentioned in slit_container doc
	#for sync of conatiners
	container_series=parent_container+"-.###"
	#only create one container 
	#copy from the parent
	container_nos = get_auto_container_nos(container_series,1)
	container_list=container_nos.split("\n")
	try:
		#we are shifting parent container data to sub or slitted container
		#so,will slit in to one sub container 
		for container in range(1):
			container_doc =frappe.get_doc(dict(doctype = "Container",
				container_no=container_list[container],
				item_code=item_doc.item_code,
				warehouse=parent_container_doc.warehouse,
				temperature=parent_container_doc.temperature,
				item_name=item_doc.item_name,
				item_group=item_doc.item_group,
				description=item_doc.description,
				purchase_document_type=self['doctype'],
				purchase_document_no=self['name'],
				primary_uom=parent_container_doc.primary_uom,
				secondary_uom=parent_container_doc.secondary_uom,
				status="Active",
				container_details=parent_container_doc.container_details,
				base_expiry_date=parent_container_doc.base_expiry_date,
				expiry_date=parent_container_doc.expiry_date,
				uom=item_doc.stock_uom,
				fg_item=parent_container_doc.fg_item,
				primary_available_qty=flt(parent_container_doc.primary_available_qty, precision),
				secondary_available_qty=flt(parent_container_doc.primary_available_qty, precision)/secondary_uom_cf,
				sub_container=1,
				parent_ref=parent_container
				))
			#copy the parent aging history of latest record
			container_doc=copy_aging_history(self,parent_container_doc,container_doc)
			slitted_container+=container_list[container]
			comment=comment+"<a href='/app/container/"+container_list[container]+"'>"+container_list[container]+"</a><br>"
			container_doc.save(ignore_permissions=True)
			frappe.db.commit()
		return comment,slitted_container
	except Exception as e:
		frappe.db.rollback()
		frappe.log_error("An error occurred: {}".format(str(e)))
		frappe.throw("An error occurred while slitting the  container,please contact the administrator.For more info check the Error Log")


def copy_aging_history(self,parent_container_doc,container_doc):
	"""Copy the parent's latest Aging History row onto the new sub container."""
	prev_trans_details=None
	prev_trans_name=frappe.get_all('Aging History', filters={'parent': parent_container_doc.name}, order_by='idx DESC', limit=1)
	if prev_trans_name:
		prev_trans_details=frappe.get_doc("Aging History",prev_trans_name)
	if prev_trans_details:
		#copy the latest aging history
		container_doc.append("aging_history",{
			"datetime":prev_trans_details.datetime,
			"warehouse":prev_trans_details.warehouse,
			"warehouse_temperature":prev_trans_details.warehouse_temperature,
			"aging_rate":prev_trans_details.aging_rate,
			"base_expiry_date":prev_trans_details.base_expiry_date,
			"rt_expiry_date":prev_trans_details.rt_expiry_date,
			"creation_document_type":self['doctype'],
			"stock_txn_reference":self['name'],
			"shelf_life_in_days":prev_trans_details.shelf_life_in_days,
			"description":"Slitted from "+self['doctype']+" ref No:"+self['name']
			})
	else:
		return container_doc
	return container_doc

def update_sle(self):
	"""Stamp the container numbers on each containerized row's Stock Ledger Entry."""
	try:
		for item in self.items:
			item_doc=frappe.get_doc("Item",item.item_code)
			if item_doc.is_containerized and item_doc.container_number_series:
				if self.system_generated:
					update_sle_for_raw(item)
				if not self.system_generated and not item.is_finished_item:
					update_sle_for_raw(item)
				elif not self.system_generated:
					#the container created for fg item not updated in row so
					#filter container from container doc update it in sle
					fg_containers=frappe.db.get_list("Container",filters={"purchase_document_no":item.parent,"fg_item":1},fields=['name'])
					all_containers = [str(d['name']) for d in fg_containers]
					str_containers=",".join(all_containers)
					if str_containers:
						sle=frappe.get_doc("Stock Ledger Entry",{"voucher_no":item.parent,"item_code":item.item_code,"voucher_detail_no":item.name})
						sle.db_set("containers",str_containers)
					frappe.db.commit()
	except KeyError as e:
		frappe.log_error("An error occurred: {}".format(str(e)))
	except Exception as e:
		frappe.log_error("An error occurred: {}".format(str(e)))

def update_sle_for_raw(item):
	"""Copy the row's containers (trailing comma stripped) to its Stock Ledger Entry."""
	containers=None
	sle=frappe.get_doc("Stock Ledger Entry",{"voucher_no":item.parent,"item_code":item.item_code,"voucher_detail_no":item.name})
	if item.containers and item.containers[-1]==",":
		containers=item.containers[:-1]
	elif item.containers:
		containers=item.containers
	sle.db_set("containers",containers)
	frappe.db.commit()

@frappe.whitelist()
def fetch_stock_transfer_records(workstation,transfer_type,return_warehouse=None,item_code=None,return_container=None):
    """Unreserved containers with stock at the workstation's input sources, as rows for a return/scrap entry."""
    warehouse_stock=[]
    warehouse_list=frappe.db.get_all("Input Sources",filters={'parenttype':'Workstation','parent':workstation},fields={'w_name'})
    for warehouse in warehouse_list:
        stock_list=frappe.db.get_all("Bin",filters={'warehouse':warehouse['w_name']},fields={'actual_qty','item_code'})
        for stock in stock_list:
            is_containerized=frappe.db.get_value('Item',{'item_code':stock['item_code']},'is_containerized')
            if stock['actual_qty']>0 and is_containerized==1:
                primary_uom_conversion=frappe.db.get_all("UOM Conversion Detail",filters={'parenttype':'Item','parent':stock['item_code'],'uom_type':"Primary UOM"},fields={'*'})
                primary_qty=stock['actual_qty']/primary_uom_conversion[0].conversion_factor
                detail={"warehouse":warehouse['w_name'],"item_code":stock['item_code'],'actual_qty':stock['actual_qty'],'primary_qty':primary_qty}
                warehouse_stock.append(detail)
    item_records=[]
    for record in warehouse_stock:
        if transfer_type=="Scrap Entry":
            container_list=frappe.db.get_all("Container",filters={'warehouse':record['warehouse'],'item_code':record['item_code'],'primary_available_qty':['>',0]},fields={'name','primary_available_qty','primary_uom'})
        else:
            container_list=frappe.db.get_all("Container",filters={'warehouse':record['warehouse'],'item_code':record['item_code'],'secondary_available_qty':['>',0.1]},fields={'name','primary_available_qty','primary_uom'})

        for container in container_list:
            if not return_container or (return_container and return_container==container['name']):
                if not return_warehouse or (return_warehouse and return_warehouse==record['warehouse']):
                    if not item_code or (item_code and item_code==record['item_code']):
                        stock_reserved_details=frappe.db.get_all("Stock Details",filters={'parent':container['name'],'reserved_qty':['>',0]},fields={'name'})
                        if len(stock_reserved_details)==0:
                            if container['primary_available_qty']>record['primary_qty']:
                                qty=record['primary_qty']
                            else:
                                qty=container['primary_available_qty']
                            item_record={'source_warehouse':record['warehouse'],'item_code':record['item_code'],'qty':qty,'uom':container['primary_uom'],'container':container['name']}
                            item_records.append(item_record)

    return item_records

@frappe.whitelist()
def fetch_return_source_warehouse(doctype, txt, searchfield, start, page_len, filters):
    """Link-field query: input source warehouses of the selected workstation."""
    if 'workstation' in filters:
        parent_warehouse = filters['workstation']
        return frappe.db.sql("""
                        select w_name
                        from `tabInput Sources`
                        where parent = %s and parenttype="Workstation"
                """, (parent_warehouse))

    else:
         frappe.throw('Please select workstation')


@frappe.whitelist()
def fetch_item_code(doctype, txt, searchfield, start, page_len, filters):
	"""Link-field query: containerized items in stock at the selected workstation's input sources."""
	if 'workstation' in filters:
		parent_warehouse = filters['workstation']
		test= frappe.db.sql("""
						select distinct it.item_code
						from `tabInput Sources` i, `tabBin` b ,
						`tabItem` it where b.warehouse=i.w_name
						and i.parent=%s
						and i.parenttype="Workstation"
						and b.actual_qty>0 and it.item_code=b.item_code
						and it.is_containerized=1
				""", (parent_warehouse))
		return test

	else:
		frappe.throw('Please select workstation')


@frappe.whitelist()
def fetch_container(doctype, txt, searchfield, start, page_len, filters):
	"""Link-field query: containers with stock at the selected workstation's input sources."""
	if 'workstation' in filters:
		parent_warehouse = filters['workstation']
		return frappe.db.sql("""
						select distinct
						c.name from `tabInput Sources` i,
						`tabBin` b ,`tabItem` it, `tabContainer` c
						where b.warehouse=i.w_name
						and i.parent=%s
						and i.parenttype="Workstation"
						and b.actual_qty>0 and it.item_code=b.item_code
						and it.is_containerized=1 and c.item_code=b.item_code
						and c.warehouse=b.warehouse and c.primary_available_qty>0
				""", (parent_warehouse))

	else:
			frappe.throw('Please select workstation')

#it will check the three float digits are equal or not
def are_floats_equal(value1, value2, tolerance=1e-3):
	return abs(value1 - value2) < tolerance

@frappe.whitelist()
def partially_reserved():
	"""Container Settings.has_partially_reserved (qty-based reservation mode); defaults to 1 if unreadable."""
	try:
		return frappe.db.get_single_value('Container Settings', 'has_partially_reserved')
	except Exception as e:
		return 1
	
@frappe.whitelist()
def support_continuous_item_mapping():
	"""Feature flag queried by the client scripts; always enabled."""
	return True


def add_containers_before_save_pl(doc):
	"""For entries made from a Pick List, auto-fill each containerized row's containers (FIFO) to cover transfer_qty."""
	if doc.pick_list:
		try:
			for item in doc.items:
				warehouse=item.s_warehouse or doc.from_warehouse
				if frappe.db.get_value("Item",
								{"name": item.item_code}, "is_containerized")==1 and item.transfer_qty>0:
					ignore_scrap_qty= frappe.db.get_value("Item",
								{"name": item.item_code}, "ignore_scrap_qty")
					if ignore_scrap_qty:
							#ignore 0.1 kg of container
							ignore_scrap_qty = 0.1

							query = frappe.db.sql("""
								SELECT name, (primary_available_qty - 0.1) as primary_available_qty, expiry_date
								FROM `tabContainer`
								WHERE item_code = '{}' AND warehouse = '{}' AND status = "Active" AND primary_available_qty > {}
								ORDER BY creation
							""".format(item.item_code, warehouse, ignore_scrap_qty), as_dict=True)
					else:
							ignore_scrap_qty = 0

							query = frappe.db.sql("""
								SELECT name, primary_available_qty, expiry_date
								FROM `tabContainer`
								WHERE item_code = '{}' AND warehouse = '{}' AND status = "Active" AND primary_available_qty > {}
								ORDER BY creation
							""".format(item.item_code, warehouse, ignore_scrap_qty), as_dict=True)
					container_list=""
					if len(query)>0:
						required_qty=item.transfer_qty
						for container in query:
							if required_qty>0:
								required_qty=required_qty-container.primary_available_qty
								container_list=container_list+container.name+","
							else:
								break
						if required_qty>0:
							frappe.throw('Stock is Not available for the Item '+item.item_code+' at the warehouse '+warehouse)
						else:
							item.containers=container_list
		except Exception as e:
			frappe.db.rollback()
			frappe.log_error("An error occurred: {}".format(str(e)))
			frappe.throw("Something went wrong : "+str(e)) 
