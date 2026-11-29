from collections import defaultdict
from typing import Iterator

from scripts.allocation import Allocation, StockKey, allocate

from .contracts import OrderRequest, PreviewItem, PreviewPart, PreviewResult


def split_amount(amount: int, weights: list[int]) -> Iterator[int]:
    total_weight = sum(weights)
    start = 0
    for weight in weights:
        end = start + weight
        yield amount * end // total_weight - amount * start // total_weight
        start = end


def set_preview_amounts(payload: OrderRequest, allocations: list[Allocation], parts: list[PreviewPart]) -> None:
    prices = {(line.model_id, line.size): line.sale_total_minor for line in payload.lines
              if line.sale_total_minor is not None}
    if not prices:
        return

    units_by_line: dict[tuple[str, str], int] = defaultdict(int)
    sale_by_supplier: dict[int, int] = defaultdict(int)
    for allocation in allocations:
        line = allocation.line
        key = (line.model_id, line.size)
        first_unit = units_by_line[key]
        last_unit = first_unit + allocation.quantity
        units_by_line[key] = last_unit
        price = prices[key]
        sale_by_supplier[allocation.candidate.supplier_id] += (
            price * last_unit // line.quantity - price * first_unit // line.quantity
        )

    for part in parts:
        part.sale_total_minor = sale_by_supplier[part.supplier_id]

    if payload.payment is None:
        return
    cod = payload.payment.total_minor - payload.payment.prepaid_minor if payload.payment.method == "cod" else 0
    weights = [sale_by_supplier[part.supplier_id] for part in parts]
    if not any(weights):
        weights = [sum(item.quantity for item in part.items) for part in parts]
    prepayments = split_amount(payload.payment.prepaid_minor, weights)
    for part, cod_minor, prepaid_minor in zip(parts, split_amount(cod, weights), prepayments, strict=True):
        part.cod_minor = cod_minor
        if payload.uses_browser:
            part.prepaid_minor = prepaid_minor


def preview_order(payload: OrderRequest, store_id: str, account_id: str,
                  live_stock: dict[StockKey, int] | None = None) -> PreviewResult:
    draft = payload.to_draft(store_id, account_id)
    counts = {"line_count": len(draft.lines), "unit_count": sum(line.quantity for line in draft.lines)}
    if live_stock is None and payload.preview_stock is None:
        return PreviewResult(outcome="validated", **counts)
    stock = live_stock if live_stock is not None else {row.key: row.quantity for row in payload.preview_stock}
    try:
        allocations = allocate(draft, stock)
    except ValueError as exc:
        return PreviewResult(outcome="insufficient_stock", message=str(exc), **counts)

    parts: dict[int, PreviewPart] = {}
    for allocation in allocations:
        candidate = allocation.candidate
        if candidate.supplier_id not in parts:
            parts[candidate.supplier_id] = PreviewPart(
                supplier_id=candidate.supplier_id, supplier_name=candidate.supplier_name, items=[],
            )
        parts[candidate.supplier_id].items.append(PreviewItem(
            model_id=allocation.line.model_id, size=allocation.line.size, quantity=allocation.quantity,
            article=candidate.article, product_id=candidate.product_id, size_id=candidate.size_id,
        ))
    preview_parts = list(parts.values())
    set_preview_amounts(payload, allocations, preview_parts)
    return PreviewResult(outcome="allocated", parts=preview_parts, **counts)
