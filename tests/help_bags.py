"""Shared test helpers, moved unchanged from test_bags.py so other test modules don't import a test module."""

import io
import json
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from PIL import Image

from app.main import create_app
from coffeedata import shots
from coffeedata.lake import Lake

from .help_app import HeaderAuth, W


def jpeg(w=3000, h=2000, exif: bool = True, orientation: int | None = None, fmt="JPEG") -> bytes:
    im = Image.new("RGB", (w, h), (120, 80, 40))
    ex = Image.Exif()
    if exif:
        ex[0x8825] = {2: (37.0, 46.0, 30.0), 1: "N"}  # GPS IFD: a location
        ex[0x010F] = "PhoneMaker"
    if orientation:
        ex[0x0112] = orientation
    out = io.BytesIO()
    im.save(out, fmt, exif=ex.tobytes() if fmt == "JPEG" else None)
    return out.getvalue()


class FakeClient:
    """Stands in for anthropic.Anthropic: records requests, returns one canned reply."""

    def __init__(
        self, label: dict | list | None = None, stop: str = "end_turn", error: Exception | None = None
    ):
        """`label` may be a list: one reply per call, in order."""
        self.calls: list[tuple[str, dict]] = []
        self.label, self.stop, self.error = label, stop, error

        def create(kind):
            def go(**kw):
                self.calls.append((kind, kw))
                if self.error:
                    raise self.error
                label = self.label.pop(0) if isinstance(self.label, list) else self.label
                text = json.dumps(label or {})
                return SimpleNamespace(
                    stop_reason=self.stop,
                    stop_details=SimpleNamespace(category="cyber") if self.stop == "refusal" else None,
                    content=[] if self.stop == "refusal" else [SimpleNamespace(type="text", text=text)],
                    usage=SimpleNamespace(input_tokens=1500, output_tokens=60),
                    model=kw["model"],
                )

            return go

        self.messages = SimpleNamespace(create=create("messages"))
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=create("beta")))


# Ten days ago: a read date over a year old is taken to have the wrong year (labels.latest_past).
ROASTED = (date.today() - timedelta(days=10)).isoformat()


LABEL = {"legible": True, "roaster": "Larkspur", "coffee": "Hambela Alaka", "roast_date": ROASTED,
         "origin": "Ethiopia", "process": "washed", "weight_g": 340}  # fmt: skip


@pytest.fixture
def catalog(lake):
    shots._catalog_cache.clear()
    con = lake.connect()
    con.execute("""create table c as select * from (values
        ('larkspur.com:1', 'Larkspur Roasting Co.', 'OR', 'Hambela Alaka', 'Ethiopia', 'Guji', 'washed', 6.47, true),
        ('larkspur.com:2', 'Larkspur Roasting Co.', 'OR', 'Hambela Natural', 'Ethiopia', 'Guji', 'natural', 6.10, true),
        ('onyx.com:7', 'Onyx Coffee Lab', 'AR', 'Hambela Alaka Lot 7', 'Ethiopia', null, 'washed', 7.00, false),
        ('onyx.com:1', 'Onyx Coffee Lab', 'AR', 'Geometry', null, null, null, 5.0, true)
    ) t(coffee_id, roaster_name, roaster_state, title, origin_country, origin_region, process, price_per_100g, in_stock)""")
    lake.write_mart("dim_coffee", con, "select *, ['bergamot', 'peach'] as tasting_notes from c")
    yield lake
    shots._catalog_cache.clear()


def app_with(lake, tmp_path, client):
    photos_lake = Lake(str(tmp_path / "photos"), tables=("photos",))
    return create_app(lake, HeaderAuth(), photos_lake=photos_lake, labels_client=client), photos_lake


def upload(c, body=None, pid="p1", ctype="image/jpeg"):
    return c.post(f"/api/photos/{pid}", content=body or jpeg(), headers=W | {"Content-Type": ctype})
