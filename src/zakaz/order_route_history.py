"""Mileage evidence for Beta is never read from or merged into the Alpha index."""
from __future__ import annotations

from itertools import groupby

from zakaz.domain import Draft, has_mileage_explanation, source_vin
from zakaz.one_c_fill import FillPlan, OrderRoute
from zakaz.one_c_search import OrderCandidate, vehicle_display_certificate
from zakaz.one_c_worker import OneCReadError
from zakaz.order_vehicle_photo import estimated_order_marks
from zakaz.photo_reading import PhotoMileageBasis


async def beta_basis(reader, store, route: OrderRoute, draft: Draft) -> PhotoMileageBasis | None:
    if draft.is_supplier_pdf and not draft.source_date:
        raise OneCReadError("Для проверки истории Beta нужна дата ремонта.")
    orders = await reader.history(route.plate, refresh=True, base="Beta")
    async with store.sessions() as session:
        estimated = await estimated_order_marks(session, {route.plate}, base="Beta")
    prior = []
    for order in orders:
        if order.plate != route.plate:
            raise OneCReadError("В журнал Beta попала другая машина. Проверьте отбор.")
        if order.mileage is None or order.mileage < 2:
            continue
        moment = order.sort_key()[0]
        if (draft.source_date and moment.date() >= draft.source_date
                or estimated.contains(route.plate, moment.date(), order.number, order.mileage)):
            continue
        if order.vin and source_vin(order.vin) != route.vin:
            continue
        prior.append(order)

    def stamp(order: OrderCandidate):
        return order.sort_key()[0]

    for moment, group in groupby(sorted(prior, key=stamp, reverse=True), key=stamp):
        matched = []
        for order in group:
            if not order.vin:
                doc = await reader.history_order(order, base="Beta")
                if not doc.source_identity_verified or not order.matches_snapshot(doc):
                    raise OneCReadError("Не удалось подтвердить предыдущий заказ Beta.")
                if doc.vin and source_vin(doc.vin) != route.vin:
                    continue
                if not doc.vin and vehicle_display_certificate(route.plate, doc.vehicle_display) != route.target_certificate:
                    raise OneCReadError("Для предыдущего заказа Beta не подтверждены VIN или СТС.")
            matched.append(order)
        if matched:
            if len({item.mileage for item in matched}) != 1:
                raise OneCReadError("У заказов Beta за одно время разные пробеги. Проверьте историю ТС.")
            order = max(matched, key=lambda row: row.number)
            return PhotoMileageBasis(date=moment.date(), mileage=order.mileage, order_number=order.number)
    return None


async def check_history(reader, store, plan: FillPlan, draft: Draft) -> None:
    if plan.pdf_mileage_adjustment and draft.order_history_base != plan.target_base:
        raise OneCReadError(
            f"Пробег рассчитан по истории другой базы. Уточните пробег в заказе по данным {plan.target_base}."
        )
    if plan.target_base == "Alpha":
        if plan.supplier_pdf and draft.order_history_base != "Alpha":
            from zakaz.domain import validate_draft
            from zakaz.oil_store import refresh_pdf_mileage

            async with store.sessions() as session:
                scoped = draft.model_copy(update={"order_history_base": "Alpha", "photo_mileage_basis": None,
                                                  "photo_mileage_confirmation": None})
                current = await refresh_pdf_mileage(session, scoped)
            for issue in validate_draft(current):
                if issue.field == "mileage":
                    raise OneCReadError(issue.message)
            if not plan.pdf_mileage_adjustment and plan.header.mileage == 1:
                raise OneCReadError("Не подтверждён пробег в Alpha. Уточните пробег до записи.")
        return
    basis = await beta_basis(reader, store, plan.route, draft)
    if plan.pdf_mileage_adjustment and plan.pdf_mileage_adjustment.basis != basis:
        raise OneCReadError("В Beta изменилась основа расчётного пробега. Уточните пробег до записи.")
    if basis and (not plan.header.mileage or plan.header.mileage < basis.mileage):
        confirmation = draft.photo_mileage_confirmation
        if not (confirmation and has_mileage_explanation(confirmation.reason) and confirmation.basis == basis
                and confirmation.mileage == plan.header.mileage and confirmation.source_date == draft.source_date
                and confirmation.plate == draft.plate and confirmation.vin == draft.vin
                and draft.order_history_base == "Beta"):
            raise OneCReadError(f"В Beta предыдущий пробег {basis.mileage} км. Уточните пробег до записи.")
    if plan.supplier_pdf and not plan.pdf_mileage_adjustment and plan.header.mileage == 1:
        raise OneCReadError("Нет подтверждённого пробега Beta. Уточните пробег до записи.")
