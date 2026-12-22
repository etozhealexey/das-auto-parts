"""group_offers: искомая деталь отдельно, аналоги по бренд+артикул."""

from app.services.pricing.grouping import OfferGroup, SearchResult, group_offers, sort_offers
from tests.helpers import dt, make_offer


def test_empty_input():
    result = group_offers([])
    assert isinstance(result, SearchResult)
    assert result.originals == []
    assert result.analog_groups == []
    assert result.total == 0
    assert result.analogs_count == 0


def test_sort_offers_stock_first_then_price():
    a = make_offer(price=300.0, is_stock=False)
    b = make_offer(price=500.0, is_stock=True)
    c = make_offer(price=200.0, is_stock=True)
    d = make_offer(price=100.0, is_stock=False)
    assert sort_offers([a, b, c, d]) == [c, b, d, a]


def test_originals_are_sorted_by_stock_then_price_and_exclude_analogs():
    partner_cheap = make_offer(cross_type=None, price=2037.38, is_stock=False, offer_key="p1")
    stock_expensive = make_offer(cross_type=None, price=2600.0, is_stock=True, offer_key="s2")
    stock_cheap = make_offer(cross_type=None, price=2500.0, is_stock=True, offer_key="s1")
    analog = make_offer(brand="NISSHINBO", code="PF-1521", cross_type=0, price=100.0, is_stock=True)

    result = group_offers([partner_cheap, analog, stock_expensive, stock_cheap])

    assert result.originals == [stock_cheap, stock_expensive, partner_cheap]
    assert result.total == 4
    assert result.analogs_count == 1


def test_analogs_grouped_by_brand_and_code_case_insensitively():
    offers = [
        make_offer(brand="Nisshinbo", code="pf-1521", cross_type=0, price=9250.05, offer_key="n1"),
        make_offer(brand="NISSHINBO", code="PF-1521", cross_type=0, price=9100.0, offer_key="n2"),
        make_offer(brand=" nisshinbo ", code=" PF-1521 ", cross_type=3, price=9000.0, offer_key="n3"),
        make_offer(brand="SANGSIN", code="SP2080", cross_type=3, price=1395.47, offer_key="s1"),
    ]
    result = group_offers(offers)

    assert len(result.analog_groups) == 2
    nisshinbo = next(g for g in result.analog_groups if g.brand.strip().upper() == "NISSHINBO")
    assert nisshinbo.count == 3
    assert [o.offer_key for o in nisshinbo.offers] == ["n3", "n2", "n1"]  # внутри группы по цене
    # бренд и артикул берутся из первого встреченного предложения
    assert (nisshinbo.brand, nisshinbo.code) == ("Nisshinbo", "pf-1521")


def test_group_name_taken_from_first_nonempty():
    offers = [
        make_offer(brand="SANGSIN", code="SP2080", cross_type=3, name=None, price=10.0),
        make_offer(brand="SANGSIN", code="SP2080", cross_type=3, name="", price=11.0),
        make_offer(brand="SANGSIN", code="SP2080", cross_type=3, name="Колодки TOYOTA CAMRY 06=>", price=12.0),
        make_offer(brand="SANGSIN", code="SP2080", cross_type=3, name="Другое имя", price=13.0),
    ]
    (group,) = group_offers(offers).analog_groups
    assert group.name == "Колодки TOYOTA CAMRY 06=>"


def test_analog_summary_uses_one_orderable_offer_and_keeps_all_details():
    offers = [
        make_offer(cross_type=3, offer_key="pack", price=500, is_stock=True, amount=1,
                   packing=2, delivery_time=dt(25)),
        make_offer(cross_type=3, offer_key="cheapest", price=650, amount=3, delivery_time=dt(31)),
        make_offer(cross_type=3, offer_key="fast", price=700, is_stock=True, amount=10,
                   delivery_time=dt(27)),
    ]
    (group,) = group_offers(offers).analog_groups
    assert group.min_price == 650
    assert group.in_stock is False
    assert group.best_delivery == dt(31)
    assert group.count == 3
    assert group.total_amount == 14
    assert [o.price for o in group.offers] == [500, 700, 650]


def test_analog_with_no_delivery_date_does_not_borrow_one_from_another_offer():
    offers = [
        make_offer(cross_type=0, offer_key="cheap", price=5, delivery_time=None),
        make_offer(cross_type=0, offer_key="dated", price=6, delivery_time=dt(29)),
    ]
    (group,) = group_offers(offers).analog_groups
    assert group.best_delivery is None
    assert group.in_stock is False
    assert group.min_price == 5


def test_analog_price_tie_uses_end_of_delivery_range_then_start():
    offers = [
        make_offer(cross_type=0, offer_key="wide", is_stock=True,
                   delivery_time=dt(25), delivery_time_max=dt(31)),
        make_offer(cross_type=0, offer_key="firm", is_stock=True, delivery_time=dt(30)),
        make_offer(cross_type=0, offer_key="narrow", delivery_time=dt(28), delivery_time_max=dt(30)),
    ]
    (group,) = group_offers(offers).analog_groups
    assert group.best_delivery == dt(28)
    assert not group.in_stock


def test_unavailable_analogs_have_no_summary_and_sort_last():
    offers = [
        make_offer(cross_type=0, offer_key=None, price=1, is_stock=True, delivery_time=dt(24)),
        make_offer(cross_type=0, offer_key="empty", amount=0, price=2, is_stock=True),
        make_offer(cross_type=0, offer_key="eur", currency="EUR", price=3),
        make_offer(cross_type=0, offer_key="free", price=0),
        make_offer(cross_type=0, offer_key="pack", amount=2000, packing=1000),
        make_offer(cross_type=0, offer_key="valid", brand="AVAILABLE", price=100),
    ]
    available, unavailable = group_offers(offers).analog_groups
    assert available.brand == "AVAILABLE"
    assert unavailable.count == 5
    assert unavailable.min_price is None
    assert unavailable.in_stock is False
    assert unavailable.best_delivery is None


def test_groups_ordered_by_displayed_stock_then_price():
    offers = [
        make_offer(brand="STOCK", offer_key="stock", cross_type=0, price=5000, is_stock=True),
        make_offer(brand="CHEAP", offer_key="cheap", cross_type=0, price=100),
        make_offer(brand="MIXED", offer_key="order", cross_type=3, price=900),
        make_offer(brand="MIXED", offer_key="fast", cross_type=3, price=1000, is_stock=True),
        make_offer(brand="MID", offer_key="mid", cross_type=0, price=500),
    ]
    result = group_offers(offers)
    assert [g.brand for g in result.analog_groups] == ["STOCK", "CHEAP", "MID", "MIXED"]
    assert result.analog_groups[-1].min_price == 900


def test_same_brand_different_codes_are_different_groups():
    offers = [
        make_offer(brand="BREMBO", code="P83117", cross_type=0, price=10.0),
        make_offer(brand="BREMBO", code="P83118", cross_type=0, price=20.0),
    ]
    assert [(g.brand, g.code) for g in group_offers(offers).analog_groups] == [("BREMBO", "P83117"), ("BREMBO", "P83118")]


def test_original_with_same_brand_code_as_analog_stays_in_originals():
    """cross_type решает, а не совпадение бренда и артикула с запросом."""
    original = make_offer(brand="TOYOTA", code="0446533471", cross_type=None, price=2037.38)
    synonym = make_offer(brand="TOYOTA", code="0446533471", cross_type=2, price=1900.0)
    result = group_offers([synonym, original])
    assert result.originals == [original]
    assert len(result.analog_groups) == 1 and result.analog_groups[0].offers == [synonym]


def test_offer_group_count_property():
    g = OfferGroup(brand="A", code="1", name=None, offers=[make_offer(price=1.0, offer_key="one"), make_offer(price=2.0)])
    assert g.count == 2 and g.min_price == 1.0


def test_featured_fastest_then_cheapest_without_stock_preference():
    fast = make_offer(offer_key="fast", price=250, is_stock=False, delivery_time=dt(28))
    cheap = make_offer(offer_key="cheap", price=100, is_stock=False, delivery_time=dt(30))
    own = make_offer(offer_key="stock", price=200, is_stock=True, delivery_time=dt(29))
    group = group_offers([own, cheap, fast]).original_groups[0]
    assert [(f.offer.offer_key, f.labels) for f in group.featured] == [
        ("fast", ["Самая быстрая доставка"]), ("cheap", ["Самая низкая цена"]),
    ]
    assert len(group.offers) == 3


def test_featured_compares_end_of_delivery_range_then_price():
    uncertain = make_offer(offer_key="range", price=100, delivery_time=dt(27), delivery_time_max=dt(31))
    firm = make_offer(offer_key="firm", price=200, delivery_time=dt(28))
    same_day = make_offer(offer_key="better", price=150, delivery_time=dt(28))
    group = group_offers([uncertain, firm, same_day]).original_groups[0]
    assert [f.offer.offer_key for f in group.featured] == ["better", "range"]


def test_same_offer_can_be_fastest_and_cheapest_without_duplicate():
    best = make_offer(offer_key="best", price=100, delivery_time=dt(27))
    other = make_offer(offer_key="other", price=200, delivery_time=dt(28))
    featured = group_offers([other, best]).original_groups[0].featured
    assert len(featured) == 1 and featured[0].offer == best
    assert featured[0].labels == ["Самая быстрая доставка", "Самая низкая цена"]


def test_unknown_delivery_is_not_marked_fastest():
    unknown = make_offer(offer_key="unknown", price=100, delivery_time=None)
    dated = make_offer(offer_key="dated", price=200, delivery_time=dt(30))
    featured = group_offers([unknown, dated]).original_groups[0].featured
    assert [f.offer.offer_key for f in featured] == ["dated", "unknown"]
    featured = group_offers([unknown]).original_groups[0].featured
    assert featured[0].labels == ["Самая низкая цена"]


def test_unavailable_offers_do_not_win_highlights_but_remain_in_full_list():
    offers = [
        make_offer(offer_key="empty", price=1, amount=0),
        make_offer(offer_key="pack", price=2, amount=2, packing=3),
        make_offer(offer_key="huge-pack", price=3, amount=2000, packing=1000),
        make_offer(offer_key=None, price=4),
        make_offer(offer_key="other-currency", price=5, currency="USD"),
        make_offer(offer_key="valid", price=100, amount=6, packing=3),
    ]
    group = group_offers(offers).original_groups[0]
    assert len(group.offers) == 6
    assert [f.offer.offer_key for f in group.featured] == ["valid"]
    assert not group_offers(offers[:-1]).original_groups[0].featured


def test_original_groups_keep_different_brands_apart_and_normalize_article():
    offers = [
        make_offer(brand="MANN", code="HU-123", offer_key="one", price=10),
        make_offer(brand=" mann ", code="HU123", offer_key="two", price=20),
        make_offer(brand="OTHER", code="HU123", offer_key="other", price=5),
    ]
    groups = group_offers(offers).original_groups
    assert sorted(g.count for g in groups) == [1, 2]
    for group in groups:
        assert len({o.brand.strip().upper() for o in group.offers}) == 1
