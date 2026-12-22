"""Группировка предложений для страницы поиска: искомая деталь отдельно, аналоги по бренду+артикулу."""

from dataclasses import dataclass, field
from datetime import UTC, datetime

from app.services.pricing.base import Offer, normalize_code

_FAR_FUTURE = datetime.max.replace(tzinfo=UTC)


def sort_offers(offers: list[Offer]) -> list[Offer]:
    """Сначала наличие на складе, затем по цене, при равной цене — по сроку (без срока в конец)."""
    return sorted(offers, key=lambda o: (not o.is_stock, o.price, o.delivery_time or _FAR_FUTURE))


@dataclass
class FeaturedOffer:
    offer: Offer
    labels: list[str]


def delivery_sort(offer: Offer):
    # Сравниваем верхнюю границу обещанного срока, затем начало интервала.
    def aware(value):
        return value.replace(tzinfo=value.tzinfo or UTC) if value else _FAR_FUTURE
    return (aware(offer.delivery_time_max or offer.delivery_time), aware(offer.delivery_time))


@dataclass
class OfferGroup:
    brand: str
    code: str
    name: str | None
    offers: list[Offer] = field(default_factory=list)

    @property
    def cheapest(self) -> Offer | None:
        """Цена, наличие и срок в строке аналога относятся к одному предложению."""
        return min(
            (o for o in self.offers if o.can_order),
            key=lambda o: (o.price, *delivery_sort(o)),
            default=None,
        )

    @property
    def featured(self) -> list[FeaturedOffer]:
        cheapest = self.cheapest
        if cheapest is None:
            return []
        fastest = min(
            (o for o in self.offers if o.delivery_time and o.can_order),
            key=lambda o: (*delivery_sort(o), o.price),
            default=None,
        )
        result = []
        if fastest:
            result.append(FeaturedOffer(fastest, ["Самая быстрая доставка"]))
        if fastest is cheapest:
            result[0].labels.append("Самая низкая цена")
        else:
            result.append(FeaturedOffer(cheapest, ["Самая низкая цена"]))
        return result

    @property
    def count(self) -> int:
        return len(self.offers)

    @property
    def min_price(self) -> float | None:
        offer = self.cheapest
        return offer.price if offer else None

    @property
    def in_stock(self) -> bool:
        offer = self.cheapest
        return offer.is_stock if offer else False

    @property
    def total_amount(self) -> int:
        return sum(o.amount for o in self.offers)

    @property
    def best_delivery(self) -> datetime | None:
        offer = self.cheapest
        return offer.delivery_time if offer else None


def _analog_sort(group: OfferGroup) -> tuple[bool, float]:
    offer = group.cheapest
    if offer is None:
        return True, float("inf")
    return not offer.is_stock, offer.price


@dataclass
class SearchResult:
    originals: list[Offer]  # предложения искомой детали, отсортированы
    analog_groups: list[OfferGroup]  # аналоги, сгруппированы по бренд+артикул

    @property
    def original_groups(self) -> list[OfferGroup]:
        groups: dict[tuple[str, str], OfferGroup] = {}
        for offer in self.originals:
            key = (offer.brand.strip().upper(), normalize_code(offer.code))
            if key not in groups:
                groups[key] = OfferGroup(offer.brand, offer.code, offer.name)
            group = groups[key]
            if not group.name and offer.name:
                group.name = offer.name
            group.offers.append(offer)
        return list(groups.values())

    @property
    def total(self) -> int:
        return len(self.originals) + sum(g.count for g in self.analog_groups)

    @property
    def analogs_count(self) -> int:
        return sum(g.count for g in self.analog_groups)


def group_offers(offers: list[Offer]) -> SearchResult:
    originals = sort_offers([o for o in offers if o.cross_type is None])
    groups: dict[tuple[str, str], OfferGroup] = {}
    for o in offers:
        if o.cross_type is None:
            continue
        key = (o.brand.strip().upper(), o.code.strip().upper())
        group = groups.get(key)
        if group is None:
            group = groups[key] = OfferGroup(brand=o.brand, code=o.code, name=o.name)
        elif not group.name and o.name:
            group.name = o.name
        group.offers.append(o)
    for g in groups.values():
        g.offers = sort_offers(g.offers)
    analog_groups = sorted(groups.values(), key=_analog_sort)
    return SearchResult(originals=originals, analog_groups=analog_groups)
