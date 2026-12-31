"""Property tests for scoring and alert tiers.

The example tests pin single cases. These search the input space for a price,
history or set of thresholds that breaks a rule:

- a price is judged only against its own route's history;
- a cheap outbound with an expensive return never pushes;
- a cheaper price or a healthier return never earns a lower tier.
"""

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from fareloot.baseline import MIN_OBS
from fareloot.config import LowestFareRule, OriginModel, ReachModel, Watchlist
from fareloot.models import Quote, Reach, Tier
from fareloot.scoring import RETURN_UNHEALTHY_Z, Thresholds, score
from fareloot.store import Store
from fareloot.watcher import score_quotes

prices = st.integers(min_value=500, max_value=300_000)
reaches = st.builds(
    Reach,
    mode=st.sampled_from(["local", "train", "overnight_train", "bus"]),
    hours=st.floats(min_value=0, max_value=30),
    cost_inr=st.integers(min_value=0, max_value=5_000),
)
# Any configuration, including very permissive ones: no threshold may unlock a
# push that the return leg or a missing baseline forbids.
thresholds = st.just(Thresholds()) | st.builds(
    Thresholds,
    jackpot=st.integers(0, 100),
    loot=st.integers(0, 100),
    steal=st.integers(0, 100),
    deal=st.integers(0, 100),
    min_saving_inr=st.integers(0, 20_000),
    min_pct_below_baseline=st.floats(0, 90),
)
ordered_thresholds = st.just(Thresholds()) | st.builds(
    lambda cuts, saving, pct: Thresholds(*sorted(cuts, reverse=True), saving, pct),
    st.lists(st.integers(1, 100), min_size=4, max_size=4),
    st.integers(0, 20_000),
    st.floats(0, 90),
)
checked_return_zs = st.floats(min_value=-10, max_value=10)
return_zs = st.none() | checked_return_zs
bad_return_zs = st.floats(min_value=RETURN_UNHEALTHY_Z, max_value=1e9, exclude_min=True)

NOW = datetime(2026, 11, 17, 12, tzinfo=UTC)


@st.composite
def usual_routes(draw):
    """A route with a settled price, and a fare anywhere from a crash to a bit over.

    Independent random prices and histories rarely reach a push, which would
    leave the rules about pushes mostly untested.
    """
    base = draw(st.integers(8_000, 100_000))
    spread = st.floats(0.92, 1.08).map(lambda f: int(base * f))
    history = draw(st.lists(spread, min_size=MIN_OBS, max_size=30))
    return int(base * draw(st.floats(0.1, 1.2))), history


# A price and the history it is judged against.
fares = usual_routes() | st.tuples(prices, st.lists(prices, max_size=40))

# Everything score() takes apart from the price, its history and the return leg.
contexts = st.fixed_dictionaries(
    {
        "reach": reaches,
        "max_reach_hours": st.floats(0, 30),
        "is_round_trip": st.booleans(),
        "global_inr_per_km": st.lists(st.floats(0.5, 100), max_size=20),
        "expires_at": st.none() | st.integers(-100, 200).map(lambda h: NOW + timedelta(hours=h)),
        "now": st.just(NOW),
        "thresholds": thresholds,
    }
)


@given(fare=fares, ctx=contexts, return_z=bad_return_zs)
def test_expensive_return_never_pushes(fare, ctx, return_z):
    price, history = fare
    ctx["is_round_trip"] = True
    result = score(price_inr=price, route_history=history, return_z=return_z, **ctx)
    assert not result.tier.pushes


@given(fare=fares, ctx=contexts, return_z=return_zs)
def test_one_way_never_pushes(fare, ctx, return_z):
    price, history = fare
    ctx["is_round_trip"] = False
    result = score(price_inr=price, route_history=history, return_z=return_z, **ctx)
    assert not result.tier.pushes


@given(fare=fares, ctx=contexts, return_z=return_zs)
def test_a_push_needs_a_baseline_and_clears_both_floors(fare, ctx, return_z):
    price, history = fare
    result = score(price_inr=price, route_history=history, return_z=return_z, **ctx)
    if result.tier.pushes:
        t = ctx["thresholds"]
        assert len(history) >= MIN_OBS
        assert result.saving_inr >= t.min_saving_inr
        assert result.pct_below >= t.min_pct_below_baseline


@given(fare=fares, ctx=contexts, return_z=return_zs, cuts=ordered_thresholds)
def test_tier_is_never_higher_than_hotness_earns(fare, ctx, return_z, cuts):
    price, history = fare
    ctx["thresholds"] = cuts
    result = score(price_inr=price, route_history=history, return_z=return_z, **ctx)
    needed = {
        Tier.NONE: 0,
        Tier.DEAL: cuts.deal,
        Tier.STEAL: cuts.steal,
        Tier.LOOT: cuts.loot,
        Tier.JACKPOT: cuts.jackpot,
    }
    assert 0 <= result.hotness <= 100
    assert result.hotness >= needed[result.tier]


@given(
    fare=fares,
    other=prices,
    ctx=contexts,
    return_z=return_zs,
    cuts=ordered_thresholds,
    km=st.none() | st.integers(100, 15_000),
)
def test_a_cheaper_price_never_ranks_lower(fare, other, ctx, return_z, cuts, km):
    price, history = fare
    ctx["thresholds"] = cuts
    cheap, dear = (
        score(
            price_inr=p,
            route_history=history,
            return_z=return_z,
            inr_per_km=p / km if km else None,
            **ctx,
        )
        for p in sorted((price, other))
    )
    assert cheap.hotness >= dear.hotness
    assert cheap.tier.rank >= dear.tier.rank


@given(fare=fares, ctx=contexts, a=checked_return_zs, b=checked_return_zs, cuts=ordered_thresholds)
def test_a_healthier_return_never_ranks_lower(fare, ctx, a, b, cuts):
    price, history = fare
    ctx["thresholds"] = cuts
    better, worse = (
        score(price_inr=price, route_history=history, return_z=z, **ctx) for z in sorted((a, b))
    )
    assert better.hotness >= worse.hotness
    assert better.tier.rank >= worse.tier.rank


@given(fare=fares, ctx=contexts, return_z=return_zs, data=st.data())
def test_history_order_does_not_matter(fare, ctx, return_z, data):
    price, history = fare
    first = score(price_inr=price, route_history=history, return_z=return_z, **ctx)
    shuffled = data.draw(st.permutations(history))
    assert score(price_inr=price, route_history=shuffled, return_z=return_z, **ctx) == first


# -- through the store and watcher ------------------------------------------

TRIP_NIGHTS = 7
BAND = (7, 10)


def _watchlist() -> Watchlist:
    # The lowest-fare rule is on with no floors, the easiest way into a push.
    return Watchlist(
        origins=[
            OriginModel(
                iata="COK", name="Kochi", reach=ReachModel(mode="local", hours=1, cost_inr=200)
            )
        ],
        destinations=["DXB", "BKK"],
        lowest_fare_rules=[
            LowestFareRule(
                destinations=["DXB"],
                min_saving_inr=0,
                min_pct_below_baseline=0,
                min_history=1,
                min_history_days=0,
            )
        ],
    )


def _quote(
    origin: str,
    destination: str,
    price: int,
    *,
    nights: int | None = TRIP_NIGHTS,
    days_ago: int = 1,
    day: int = 0,
) -> Quote:
    depart = date.today() + timedelta(days=40 + day)
    return Quote(
        origin=origin,
        destination=destination,
        depart_date=depart,
        return_date=None if nights is None else depart + timedelta(days=nights),
        price_inr=price,
        distance_km=2700,
        observed_at=datetime.now(UTC) - timedelta(days=days_ago),
    )


def _score_one(rows: list[Quote], quote: Quote, reverse: list[Quote]):
    with Store(Path(":memory:")) as store:
        store.record(rows)
        [deal] = score_quotes(
            store,
            _watchlist(),
            [quote],
            reverse_quotes={("COK", "DXB"): reverse},
            as_of=datetime.now(UTC),
        )
    return deal


def _own_history(forward: list[int], back: list[int]) -> list[Quote]:
    rows = [_quote("COK", "DXB", p, days_ago=1 + i % 30, day=i % 5) for i, p in enumerate(forward)]
    rows += [
        _quote("DXB", "COK", p, nights=None, days_ago=1 + i % 30, day=i % 5)
        for i, p in enumerate(back)
    ]
    return rows


# Rows that are not this quote's history: other destinations, other trip bands
# and one-ways on the same route, and round trips in the opposite direction.
other_rows = st.one_of(
    st.tuples(st.just(("COK", "BKK")), st.none() | st.integers(1, 21)),
    st.tuples(st.just(("BKK", "COK")), st.none() | st.integers(1, 21)),
    st.tuples(
        st.just(("COK", "DXB")),
        st.none() | st.integers(1, 30).filter(lambda n: not BAND[0] <= n <= BAND[1]),
    ),
    st.tuples(st.just(("DXB", "COK")), st.integers(1, 21)),
).flatmap(
    lambda shape: st.builds(
        _quote,
        st.just(shape[0][0]),
        st.just(shape[0][1]),
        prices,
        nights=st.just(shape[1]),
        days_ago=st.integers(1, 60),
        day=st.integers(0, 4),
    )
)


@settings(deadline=None, max_examples=75)
@given(
    price=prices,
    forward=st.lists(prices, min_size=1, max_size=25),
    back=st.lists(prices, max_size=10),
    back_price=prices,
    noise=st.lists(other_rows, min_size=1, max_size=30),
)
def test_other_routes_never_change_a_score(price, forward, back, back_price, noise):
    own = _own_history(forward, back)
    quote = _quote("COK", "DXB", price, days_ago=0)
    reverse = [_quote("DXB", "COK", back_price, nights=None, days_ago=0, day=TRIP_NIGHTS)]

    alone = _score_one(own, quote, reverse)
    crowded = _score_one(own + noise, quote, reverse)

    assert crowded == alone


@settings(deadline=None, max_examples=75)
@given(
    price=prices,
    forward=st.lists(prices, min_size=MIN_OBS, max_size=25),
    back=st.lists(st.integers(5_000, 20_000), min_size=MIN_OBS, max_size=15),
    # Far above any history in the range above, whatever its spread.
    back_price=st.integers(200_000, 1_000_000),
)
def test_expensive_return_blocks_even_a_new_lowest_fare(price, forward, back, back_price):
    quote = _quote("COK", "DXB", price, days_ago=0)
    reverse = [_quote("DXB", "COK", back_price, nights=None, days_ago=0, day=TRIP_NIGHTS)]

    deal = _score_one(_own_history(forward, back), quote, reverse)

    assert deal.return_status == "overpriced"
    assert not deal.tier.pushes
    assert not deal.lowest_in_window
