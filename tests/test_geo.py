import pytest

from sneak.game.geo import haversine_m, within_radius


def test_same_point_is_zero() -> None:
    assert haversine_m(37.788, -122.4075, 37.788, -122.4075) == 0


def test_known_distance_sf_to_oakland() -> None:
    # Ferry Building (SF) to Jack London Square (Oakland) is roughly 10.2 km as the crow flies.
    distance = haversine_m(37.7955, -122.3937, 37.7946, -122.2775)
    assert distance == pytest.approx(10_200, rel=0.05)


def test_one_degree_latitude() -> None:
    assert haversine_m(0, 0, 1, 0) == pytest.approx(111_195, rel=0.001)


def test_within_radius() -> None:
    assert within_radius(37.789, -122.4075, 37.788, -122.4075, 200)
    assert not within_radius(37.800, -122.4075, 37.788, -122.4075, 200)
