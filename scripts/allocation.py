"""Supplier allocation for a draft WooCommerce order."""

from dataclasses import dataclass
from itertools import combinations
import json
from pathlib import Path


StockKey = tuple[int, int, int]


@dataclass(frozen=True)
class Candidate:
    supplier_id: int
    supplier_name: str
    priority: int
    article: str
    product_id: int
    size_id: int
    size_label: str

    @property
    def stock_key(self) -> StockKey:
        return self.supplier_id, self.product_id, self.size_id


@dataclass(frozen=True)
class OrderLine:
    model_id: str
    size: str
    quantity: int
    candidates: tuple[Candidate, ...]


@dataclass(frozen=True)
class Order:
    store_id: str
    crm_account_id: str
    external_order_id: str
    lines: tuple[OrderLine, ...]


@dataclass(frozen=True)
class Allocation:
    line: OrderLine
    candidate: Candidate
    quantity: int


def load_order(path: Path) -> Order:
    return parse_order(json.loads(path.read_text(encoding="utf-8")))


def parse_order(data: dict) -> Order:
    lines = tuple(OrderLine(
        model_id=line["model_id"], size=line["size"], quantity=line["quantity"],
        candidates=tuple(Candidate(**candidate) for candidate in line["candidates"]),
    ) for line in data["lines"])
    order = Order(data["store_id"], data["crm_account_id"], data["external_order_id"], lines)
    if not lines or not all(isinstance(value, str) and value.strip() for value in (
        order.store_id, order.crm_account_id, order.external_order_id,
    )):
        raise ValueError("The order requires a store, CRM account, external ID and at least one line.")

    requested_sizes = set()
    inventory_keys = set()
    supplier_names = {}
    model_priorities = {}
    for line in lines:
        model_size = (line.model_id, line.size)
        if not all(isinstance(value, str) and value.strip() for value in model_size):
            raise ValueError("Each line requires a model and size.")
        if model_size in requested_sizes:
            raise ValueError(f"Combine repeated lines for {line.model_id}, size {line.size} into one line.")
        requested_sizes.add(model_size)
        if type(line.quantity) is not int or line.quantity < 1 or not line.candidates:
            raise ValueError(f"Size {line.size} requires a positive quantity and supplier candidates.")
        line_suppliers = set()
        for candidate in line.candidates:
            if not all(type(value) is int and value > 0 for value in (*candidate.stock_key, candidate.priority)):
                raise ValueError("Supplier, product and size IDs and supplier priority must be positive integers.")
            if not all(isinstance(value, str) and value.strip() for value in (
                candidate.supplier_name, candidate.article, candidate.size_label,
            )):
                raise ValueError("Each candidate requires a supplier name, article and size label.")
            if candidate.supplier_id in line_suppliers or candidate.stock_key in inventory_keys:
                raise ValueError("Each size needs distinct supplier candidates and a unique inventory pool.")
            line_suppliers.add(candidate.supplier_id)
            inventory_keys.add(candidate.stock_key)
            if supplier_names.setdefault(candidate.supplier_id, candidate.supplier_name) != candidate.supplier_name:
                raise ValueError(f"Conflicting names for supplier {candidate.supplier_id}.")
            model_supplier = (line.model_id, candidate.supplier_id)
            if model_priorities.setdefault(model_supplier, candidate.priority) != candidate.priority:
                raise ValueError(f"Supplier priority must be consistent across sizes of model {line.model_id}.")
    return order


def allocate(order: Order, stock: dict[StockKey, int]) -> list[Allocation]:
    models: dict[str, list[OrderLine]] = {}
    for line in order.lines:
        models.setdefault(line.model_id, []).append(line)

    result = []
    for model_id, lines in models.items():
        ranked = {
            candidate.supplier_id: candidate.priority
            for line in lines for candidate in line.candidates
            if stock[candidate.stock_key] > 0
        }
        supplier_ids = sorted(ranked, key=lambda supplier_id: (ranked[supplier_id], supplier_id))
        capacities = [
            {candidate.supplier_id: stock[candidate.stock_key] for candidate in line.candidates}
            for line in lines
        ]

        def covers(suppliers: tuple[int, ...]) -> bool:
            return all(
                sum(capacity.get(supplier_id, 0) for supplier_id in suppliers) >= line.quantity
                for line, capacity in zip(lines, capacities, strict=True)
            )

        if not covers(tuple(supplier_ids)):
            raise ValueError(f"The confirmed stock cannot cover every size of model {model_id}.")
        selected = next(
            group
            for count in range(1, len(supplier_ids) + 1)
            for group in combinations(supplier_ids, count)
            if covers(group)
        )
        for line, capacity in zip(lines, capacities, strict=True):
            remaining = line.quantity
            candidates = {candidate.supplier_id: candidate for candidate in line.candidates}
            for supplier_id in selected:
                quantity = min(remaining, capacity.get(supplier_id, 0))
                if quantity:
                    result.append(Allocation(line, candidates[supplier_id], quantity))
                    remaining -= quantity
    return result
