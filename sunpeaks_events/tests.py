import datetime
import io
import os
import tempfile
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from PIL import Image

from bdh_sdk import storage
from bdh_sdk.testing import FakeBroker

from . import assistant, ics, images, provides, refresh, scraper
from .plugin import SHARES

FIXTURES = Path(__file__).parent / "tests"
UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 11, 15, 12, tzinfo=UTC)


def fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


def event(slug):
    return scraper.parse_event(fixture(f"{slug}.html"), slug)


def jpeg(size=(3000, 2000), exif=True):
    img = Image.new("RGB", size, (200, 40, 40))
    out = io.BytesIO()
    kwargs = {}
    if exif:
        ex = Image.Exif()
        ex[0x010F] = "TestCam"  # Make
        kwargs["exif"] = ex.tobytes()
    img.save(out, "JPEG", quality=90, **kwargs)
    return out.getvalue()


class Resp:
    def __init__(self, status=200, content=b"", headers=None):
        self.status_code, self.content, self.headers = status, content, headers or {}


class FakeFetcher:
    """Serves fixture pages and generated pictures; records requests."""

    SLUGS = ("torchlight-parade", "artisan-market", "live-music-at-masas-bar-grill",
             "the-stoke-series-session-one", "no-image")

    def __init__(self, listing=None, broken=()):
        self.requests = []
        self.listing = listing
        self.broken = set(broken)
        self.image = jpeg()

    def text(self, url):
        self.requests.append(url)
        if url == scraper.LIST_URL:
            if self.listing is not None:
                return self.listing
            links = "".join(f'<a class="teaser-link" href="{scraper.EVENT_PATH}{s}">x</a>'
                            for s in self.SLUGS)
            select = fixture("list.html").split("<form>")[1].split("</form>")[0]
            return f"<html><body><form>{select}</form>{links}</body></html>"
        if url.startswith(scraper.LIST_URL + "?category="):
            if url.endswith("=397"):
                return fixture("list_397.html")
            return "<html></html>"
        slug = url.rsplit("/", 1)[1]
        if slug in self.broken:
            raise scraper.FetchError("HTTP 404")
        return fixture(f"{slug}.html")

    def get(self, url, headers=None):
        self.requests.append(url)
        if headers and headers.get("If-None-Match") == '"v1"':
            return Resp(304)
        return Resp(200, self.image, {"ETag": '"v1"'})


class ListParseTests(TestCase):
    def test_slugs_in_order_without_repeats(self):
        slugs = scraper.parse_list(fixture("list.html"))
        self.assertEqual(len(slugs), 39)
        self.assertEqual(len(set(slugs)), 39)
        self.assertIn("torchlight-parade", slugs)
        self.assertNotIn("not-ours", slugs)  # other hosts' links are ignored

    def test_categories(self):
        cats = dict(scraper.parse_categories(fixture("list.html")))
        self.assertEqual(cats["397"], "Live Music")
        self.assertEqual(cats["395"], "Food & Drink")
        self.assertNotIn("All", cats)


class DetailParseTests(TestCase):
    def test_timed_single_event(self):
        e = event("torchlight-parade")
        self.assertEqual(e.title, "Torchlight Parade")
        self.assertTrue(e.image_url.startswith("https://"))
        self.assertTrue(e.description)
        self.assertEqual(len(e.instances), 1)
        inst = e.instances[0]
        self.assertFalse(inst.all_day)
        self.assertEqual(inst.start.isoformat(), "2026-12-31T20:00:00-07:00")
        self.assertEqual(inst.end.isoformat(), "2026-12-31T21:00:00-07:00")

    def test_multi_day_all_day_with_schedule_and_free(self):
        e = event("artisan-market")
        self.assertEqual([(str(i.start), str(i.end)) for i in e.instances],
                         [("2026-12-11", "2026-12-13")])
        self.assertTrue(e.instances[0].all_day)
        self.assertEqual(e.price, "Free")
        self.assertIn("Sun Peaks Centre", e.location)
        self.assertEqual(e.schedule, [
            ("16:00", "19:00", "Friday December 11, 2026 — Featuring vendors in the Great Hall"),
            ("11:00", "17:00", "Saturday December 12, 2026"),
            ("10:00", "16:00", "Sunday December 13, 2026"),
        ])

    def test_recurring_dates(self):
        e = event("live-music-at-masas-bar-grill")
        self.assertEqual(len(e.instances), 10)
        self.assertEqual(len({i.start for i in e.instances}), 10)
        self.assertEqual(e.location, "Masa's Bar + Grill")

    def test_schedule_ranges_and_price(self):
        e = event("the-stoke-series-session-one")
        self.assertEqual(e.price, "$15 per athlete")
        self.assertEqual(e.location, "Base Camp Terrain Park")
        self.assertEqual(e.schedule[0], ("15:30", "16:30", "Check in and Bib Pick-up at the bottom of Base Camp"))
        self.assertEqual(len(e.schedule), 6)

    def test_schedule_single_times_and_ticket_options(self):
        e = event("gala")
        self.assertEqual(e.location, "Sun Peaks Grand Ballroom")
        self.assertTrue(e.price.startswith("Single Ticket: $149 plus GST; Table of 10"))
        self.assertEqual(e.schedule[0][:2], ("17:30", ""))
        self.assertIn("Later in the Evening: Live auction", e.schedule[1][2])

    def test_timed_range_over_days(self):
        e = event("bill-fell-photography-art-show-sale")
        self.assertTrue(e.price.startswith("By donation"))
        self.assertEqual(len(e.instances), 1)
        self.assertEqual((e.instances[0].end - e.instances[0].start).days, 1)

    def test_no_price_no_image(self):
        e = event("no-image")
        self.assertEqual(e.image_url, "")
        self.assertEqual(e.price, "")
        self.assertTrue(e.instances[0].all_day)
        self.assertIsNone(e.instances[0].end)

    def test_time_range_parsing(self):
        self.assertEqual(scraper.parse_time_range("3:30pm to 4:30pm Check in"),
                         ("15:30", "16:30", "Check in"))
        self.assertEqual(scraper.parse_time_range("12 a.m. – 1 AM"), ("00:00", "01:00", ""))
        self.assertEqual(scraper.parse_time_range("Doors at 7pm, show 8pm"),
                         ("19:00", "", "Doors at , show 8pm"))
        self.assertIsNone(scraper.parse_time_range("Later in the evening"))


class IcsTests(TestCase):
    def calendar(self, *slugs, images_=None):
        return ics.build_calendar([event(s) for s in slugs], images_, now=NOW).decode()

    def unfolded(self, text):
        return text.replace("\r\n ", "")

    def test_structure_and_folding(self):
        text = self.calendar("artisan-market", "the-stoke-series-session-one", "gala")
        self.assertTrue(text.startswith("BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"))
        self.assertTrue(text.endswith("END:VCALENDAR\r\n"))
        self.assertIn("X-WR-CALNAME:Sun Peaks events", text)
        for line in text.split("\r\n"):
            self.assertLessEqual(len(line.encode()), 75, line)
        self.assertNotIn("\n", text.replace("\r\n", ""))

    def test_fold_is_utf8_safe(self):
        line = "SUMMARY:" + "é—" * 60
        folded = ics.fold(line)
        for part in folded.split("\r\n"):
            self.assertLessEqual(len(part.encode()), 75)
        self.assertEqual(folded.replace("\r\n ", ""), line)

    def test_escaping(self):
        self.assertEqual(ics.escape("a,b;c\\d\ne"), "a\\,b\\;c\\\\d\\ne")

    def test_all_day_range(self):
        text = self.unfolded(self.calendar("artisan-market", images_={"artisan-market": "artisan-market.webp"}))
        self.assertIn("UID:artisan-market-20261211@sunpeaks-events.bdh", text)
        self.assertIn("DTSTART;VALUE=DATE:20261211\r\nDTEND;VALUE=DATE:20261214", text)
        self.assertIn("IMAGE;VALUE=URI:bdh-share:artisan-market.webp", text)
        self.assertIn("X-BDH-PRICE:Free", text)
        self.assertIn("X-BDH-SCHEDULE:16:00–19:00|Friday December 11\\, 2026 — Featuring", text)

    def test_timed_in_utc_and_split_daily(self):
        text = self.unfolded(self.calendar("torchlight-parade", "bill-fell-photography-art-show-sale"))
        self.assertIn("DTSTART:20270101T030000Z\r\nDTEND:20270101T040000Z", text)
        self.assertIn("UID:bill-fell-photography-art-show-sale-20261218@", text)
        self.assertIn("UID:bill-fell-photography-art-show-sale-20261219@", text)
        self.assertIn("DTSTART:20261218T210000Z\r\nDTEND:20261219T030000Z", text)
        self.assertIn("DTSTART:20261219T210000Z\r\nDTEND:20261220T030000Z", text)
        self.assertNotIn("IMAGE", text)

    def test_recurring_and_stable_uids(self):
        a = self.calendar("live-music-at-masas-bar-grill")
        b = ics.build_calendar([event("live-music-at-masas-bar-grill")], now=NOW + datetime.timedelta(hours=1)).decode()
        self.assertEqual(ics.event_count(a.encode()), 10)
        uids = [line for line in a.split("\r\n") if line.startswith("UID:")]
        self.assertEqual(len(set(uids)), 10)
        self.assertEqual(uids, [line for line in b.split("\r\n") if line.startswith("UID:")])

    def test_past_occurrences_dropped(self):
        later = datetime.datetime(2027, 1, 1, tzinfo=UTC)
        text = ics.build_calendar([event("live-music-at-masas-bar-grill")], now=later).decode()
        self.assertEqual(ics.event_count(text.encode()), 4)  # Jan 2, 9, 16 and 23
        self.assertNotIn("live-music-at-masas-bar-grill-20261226", text)

    def test_categories(self):
        e = event("torchlight-parade")
        e.categories = ["Food & Drink", "Village, Plaza"]
        text = self.unfolded(ics.build_calendar([e], now=NOW).decode())
        self.assertIn("CATEGORIES:Food & Drink,Village\\, Plaza", text)


class ImageTests(TestCase):
    def test_resize_to_webp_without_metadata(self):
        out = images.to_webp(jpeg())
        with Image.open(io.BytesIO(out)) as img:
            self.assertEqual(img.format, "WEBP")
            self.assertEqual(max(img.size), images.MAX_EDGE)
            self.assertNotIn("exif", img.info)
            self.assertNotIn("icc_profile", img.info)
        self.assertLess(len(out), 200_000)

    def test_small_image_not_enlarged(self):
        with Image.open(io.BytesIO(images.to_webp(jpeg((800, 600), exif=False)))) as img:
            self.assertEqual(img.size, (800, 600))

    def test_cached_with_etag(self):
        fetcher = FakeFetcher()
        with tempfile.TemporaryDirectory() as d:
            first = images.fetch_image(fetcher, "a", "https://x/a.jpg", d)
            second = images.fetch_image(fetcher, "a", "https://x/a.jpg", d)
            self.assertEqual(first, second)
            self.assertTrue((Path(d) / "a.webp").exists())
            images.prune(d, [])
            self.assertEqual(list(Path(d).iterdir()), [])

    def test_attachment_key(self):
        self.assertEqual(images.attachment_key("torchlight-parade"), "torchlight-parade.webp")
        self.assertLessEqual(len(images.attachment_key("x" * 100)), 64)


class RefreshTests(TestCase):
    def setUp(self):
        storage.set_state_backend(None)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = {k: v for k, v in os.environ.items() if k != "BDH_APP_ID"}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def broker(self):
        fb = FakeBroker(install=True, app_id="sunpeaks_events")
        fb.set_manifest_shares("sunpeaks_events", SHARES)
        return fb

    def run_refresh(self, fetcher):
        return refresh.refresh(fetcher, self.tmp.name, NOW)

    def test_publishes_calendar_with_images(self):
        with self.broker() as fb:
            st = self.run_refresh(FakeFetcher())
            revs = fb.share_revisions[("sunpeaks_events", "events")]
            self.assertEqual(st["revision"], 1)
            self.assertEqual(len(revs), 1)
            self.assertEqual(st["last_error"], "")
            self.assertEqual(st["events"], 5)
            self.assertEqual(st["images"], 4)  # no-image has none
            self.assertEqual(sorted(revs[0]["attachments"]), [
                "artisan-market.webp", "live-music-at-masas-bar-grill.webp",
                "the-stoke-series-session-one.webp", "torchlight-parade.webp"])
            main = fb.share_blobs[("sunpeaks_events", revs[0]["main"])]
            self.assertEqual(main["mime"], "text/calendar")
            text = main["data"].decode().replace("\r\n ", "")
            self.assertIn("CATEGORIES:Live Music", text)
            self.assertIn("IMAGE;VALUE=URI:bdh-share:torchlight-parade.webp", text)

            # Unchanged site: nothing republished, pictures served from cache.
            fetcher = FakeFetcher()
            st = self.run_refresh(fetcher)
            self.assertEqual(st["revision"], 1)
            self.assertEqual(len(fb.ops("shares.publish")), 1)

    def test_skips_broken_event_pages(self):
        with self.broker() as fb:
            st = self.run_refresh(FakeFetcher(broken={"torchlight-parade"}))
            self.assertEqual(st["events"], 4)
            self.assertEqual(st["skipped"], 1)
            self.assertEqual(len(fb.ops("shares.publish")), 1)

    def test_no_events_does_not_publish(self):
        with self.broker() as fb:
            st = self.run_refresh(FakeFetcher(listing="<html><body>Maintenance</body></html>"))
            self.assertIn("No events found", st["last_error"])
            self.assertEqual(fb.ops("shares.publish"), [])
            self.assertIsNone(st.get("revision"))

    def test_listing_failure_keeps_previous_revision(self):
        with self.broker() as fb:
            self.run_refresh(FakeFetcher())
            fetcher = FakeFetcher()
            fetcher.text = mock.Mock(side_effect=scraper.FetchError("HTTP 503"))
            st = self.run_refresh(fetcher)
            self.assertIn("HTTP 503", st["last_error"])
            self.assertEqual(st["revision"], 1)
            self.assertEqual(len(fb.ops("shares.publish")), 1)

    def test_staleness(self):
        self.assertTrue(refresh.is_stale(NOW))
        refresh._save(last_attempt=NOW.isoformat(), last_error="")
        self.assertFalse(refresh.is_stale(NOW + datetime.timedelta(hours=2)))
        self.assertTrue(refresh.is_stale(NOW + datetime.timedelta(hours=3)))
        refresh._save(last_error="boom")
        self.assertTrue(refresh.is_stale(NOW + datetime.timedelta(minutes=45)))


class OpeningDayTests(RefreshTests):
    """The resort's "Winter Opening Day" event becomes the hub's winter start."""

    def test_refresh_records_opening_day(self):
        with self.broker():  # the "no-image" page is Winter Opening Day
            st = self.run_refresh(FakeFetcher())
            hint = provides.season()
        self.assertEqual(st["opens_on"], "2026-11-21")
        self.assertEqual((hint.season, hint.opens_on), ("winter", datetime.date(2026, 11, 21)))

    def test_no_opening_event_means_no_hint(self):
        with self.broker():
            refresh._save(opens_on="2026-11-21")
            self.assertIsNotNone(provides.season())
            st = self.run_refresh(FakeFetcher(broken={"no-image"}))
            hint = provides.season()
        self.assertEqual(st["opens_on"], "")
        self.assertIsNone(hint)

    def test_opening_day_by_title_and_bad_dates(self):
        ev = scraper.Event("opening", " Winter Opening Day ", "u", instances=[
            scraper.Instance(datetime.datetime(2026, 11, 27, 9, tzinfo=UTC)),
            scraper.Instance(datetime.datetime(2026, 11, 26, 18, 30, tzinfo=UTC))])
        self.assertEqual(refresh.opening_day([event("gala"), ev]), datetime.date(2026, 11, 26))
        self.assertIsNone(refresh.opening_day([event("gala")]))
        self.assertIsNone(provides.build_season("not a date"))
        self.assertIsNone(provides.build_season(None))

    def test_declared_to_hub(self):
        from .plugin import spec
        self.assertEqual(spec.provides, {"season": "sunpeaks_events.provides.season"})


class ViewTests(TestCase):
    def setUp(self):
        storage.set_state_backend(None)
        refresh._save(last_attempt=datetime.datetime.now(UTC).isoformat(),
                      last_refresh=datetime.datetime.now(UTC).isoformat(),
                      events=3, entries=4, revision=2, last_error="")

    def test_page(self):
        r = self.client.get(reverse("sunpeaks_events"))
        self.assertContains(r, "Settings → Apps → Sun Peaks Events → Sharing")
        self.assertContains(r, "3 events")
        self.assertNotContains(r, "spe-refresh")

    def test_refresh_requires_admin(self):
        with mock.patch.object(refresh, "refresh_async", return_value=True) as start:
            r = self.client.post(reverse("sunpeaks_events_refresh"))
            self.assertEqual(r.status_code, 403)
            start.assert_not_called()
            admin = get_user_model().objects.create_superuser("admin", "a@example.com", "pw")
            self.client.force_login(admin)
            r = self.client.post(reverse("sunpeaks_events_refresh"))
            self.assertEqual(r.status_code, 200)
            start.assert_called_once()

    def test_status(self):
        from .homepage import status

        st = status()
        self.assertEqual(st.text, "4 upcoming events")


LODGE = datetime.timezone(datetime.timedelta(hours=-7))


def at(*args):
    return datetime.datetime(*args, tzinfo=LODGE)


def ev(title, *instances, where="", price="", about="", kinds=(), schedule=()):
    return scraper.Event(title.lower().replace(" ", "-"), title, "https://x/" + title, description=about,
                         location=where, price=price, categories=list(kinds), schedule=list(schedule),
                         instances=[scraper.Instance(*i) for i in instances])


EVENTS = [
    ev("Torchlight Parade", (at(2026, 12, 11, 19), at(2026, 12, 11, 20)), where="Village Day Plaza",
       price="Free", about="Watch the ski school ski down by torchlight.", kinds=["Family"]),
    ev("Live Music at Masa's", (at(2026, 12, 11, 21), at(2026, 12, 11, 23, 30)),
       (at(2026, 12, 12, 21), at(2026, 12, 12, 23, 30)), (at(2026, 12, 18, 21),),
       where="Masa's Bar + Grill", kinds=["Live Music"]),
    ev("Artisan Market", (datetime.date(2026, 12, 11), datetime.date(2026, 12, 13)), where="Sun Peaks Centre",
       price="Free", schedule=[("16:00", "19:00", "Friday December 11, 2026 — in the Great Hall"),
                               ("11:00", "17:00", "Saturday December 12, 2026"),
                               ("10:00", "16:00", "Sunday December 13, 2026")]),
    ev("Art Show", (datetime.date(2026, 12, 10), datetime.date(2026, 12, 20)), where="Gallery"),
    ev("Old Race", (at(2026, 12, 1, 10), at(2026, 12, 1, 12))),
    ev("New Year's Fireworks", (at(2026, 12, 31, 21),), where="Village", kinds=["Celebrations"]),
]


class AssistantToolTests(TestCase):
    """The assistant's events lookup, run the way the hub runs it (FakeBroker sessions)."""

    def setUp(self):
        from bdh_sdk import Stay, settings

        storage.set_state_backend(None)
        saved = settings._store
        self.broker = FakeBroker(grants=("tools.*", "state.*", "shares.*"), install=True, app_id="sunpeaks_events")
        self.broker.start()
        self.addCleanup(settings.set_store, saved)
        self.addCleanup(self.broker.stop)
        self.broker.stay = Stay(guest="Smith")  # a voice session during a stay is in guest mode
        self.now = at(2026, 12, 11, 15)  # Friday 3 pm at the lodge
        assistant.save(EVENTS, self.now - datetime.timedelta(hours=2))
        for target, kwargs in (("sunpeaks_events.assistant.utc_now", {"side_effect": lambda: self.now}),
                               ("sunpeaks_events.refresh.maybe_refresh_async", {}),
                               ("sunpeaks_events.refresh.refresh_async", {})):
            patcher = mock.patch(target, **kwargs)
            setattr(self, target.rsplit(".", 1)[1], patcher.start())
            self.addCleanup(patcher.stop)

    def call(self, args=None):
        from bdh_sdk import tools as sdk_tools

        self.broker.assistant_tools.clear()
        for tool in assistant.tools(mode="guest"):
            self.broker.add_tool(tool, lambda a, t=tool.id: assistant.run_tool(t, a, mode="guest"))
        return sdk_tools.call_tool(sdk_tools.open_session(), "events", args)

    def events(self, **args):
        result = self.call(args)
        self.assertTrue(result["ok"], result)
        return result["result"]

    def error(self, **args):
        result = self.call(args)
        self.assertFalse(result["ok"], result)
        return result["error"]

    def test_every_mode_gets_one_readonly_lookup(self):
        from bdh_sdk import ALL_MODES, hooks
        from .plugin import spec

        for mode in sorted(ALL_MODES):
            with self.subTest(mode=mode):
                tools = assistant.tools(mode=mode)
                self.assertEqual([t.id for t in tools], ["events"])
                self.assertEqual((tools[0].modes, tools[0].readonly, tools[0].confirm), (ALL_MODES, True, False))
                self.assertLessEqual(len(tools[0].description), 300)
        self.assertEqual([t["id"] for t in hooks.run(spec, "tools", mode="guest")], ["events"])

    def test_today_and_tonight_by_default(self):
        self.assertEqual(self.events(), {"when": "today", "found": "4 events", "events": [
            {"title": "Art Show", "when": "all day today", "where": "Gallery"},
            {"title": "Artisan Market", "when": "today 4 pm to 7 pm", "where": "Sun Peaks Centre"},
            {"title": "Torchlight Parade", "when": "tonight 7 pm to 8 pm", "where": "Village Day Plaza"},
            {"title": "Live Music at Masa's", "when": "tonight 9 pm to 11:30 pm", "where": "Masa's Bar + Grill"},
        ]})

    def test_tonight_skips_all_day_and_gives_detail(self):
        out = self.events(day="tonight")
        self.assertEqual((out["when"], out["found"]), ("tonight", "3 events"))
        self.assertEqual([e["title"] for e in out["events"]],
                         ["Artisan Market", "Torchlight Parade", "Live Music at Masa's"])
        self.assertEqual(out["events"][1], {"title": "Torchlight Parade", "when": "tonight 7 pm to 8 pm",
                                            "where": "Village Day Plaza", "price": "Free",
                                            "about": "Watch the ski school ski down by torchlight."})
        self.now = at(2026, 12, 11, 19, 30)
        self.assertEqual(self.events(day="tonight")["events"][0]["when"], "on now until 8 pm")

    def test_weekend_groups_repeats(self):
        out = self.events(day="this weekend")
        self.assertEqual(out["when"], "this weekend")
        self.assertEqual([(e["title"], e["when"]) for e in out["events"]], [
            ("Artisan Market", "today 4 pm to 7 pm, tomorrow 11 am to 5 pm, Sunday 10 am to 4 pm"),
            ("Torchlight Parade", "tonight 7 pm to 8 pm"),
            ("Live Music at Masa's", "tonight 9 pm to 11:30 pm, tomorrow 9 pm to 11:30 pm"),
            ("Art Show", "all day tomorrow, all day Sunday"),
        ])

    def test_query_and_next_one(self):
        self.assertEqual([e["title"] for e in self.events(query="live music")["events"]], ["Live Music at Masa's"])
        self.assertEqual(self.events(day="saturday", query="masas")["found"], "1 event matching masas")
        self.assertEqual(self.events(day="tomorrow", query="fireworks"), {
            "when": "tomorrow", "found": "Nothing matching fireworks on the Sun Peaks events calendar tomorrow.",
            "next": "New Year's Fireworks, Thursday December 31 at 9 pm, at Village"})
        self.assertNotIn("next", self.events(query="kids"))

    def test_days_and_dates(self):
        local = self.now.replace(tzinfo=None)
        midnight = local.replace(hour=0)
        cases = {
            "tomorrow night": (midnight + datetime.timedelta(hours=41), midnight + datetime.timedelta(hours=52),
                               "tomorrow night"),
            "Sunday": (midnight + datetime.timedelta(days=2), midnight + datetime.timedelta(days=3), "Sunday"),
            "december 31st": (datetime.datetime(2026, 12, 31), datetime.datetime(2027, 1, 1),
                              "Thursday December 31"),
            "this week": (local, midnight + datetime.timedelta(days=7), "the next 7 days"),
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(assistant.window(text, None, local), expected)
        self.assertEqual(assistant.window("", 3, local), (local, midnight + datetime.timedelta(days=3),
                                                          "the next 3 days"))
        self.assertEqual(self.events(days=14)["found"], "4 events")
        self.assertTrue(self.error(day="whenever").startswith("I can't tell which day 'whenever' is"))
        self.assertTrue(self.error(day="this morning").startswith("This morning is already over"))

    def test_loading_and_stale(self):
        assistant.save(EVENTS, self.now - datetime.timedelta(days=3))
        self.assertEqual(self.events(day="tonight")["note"], "The events list was last updated 3 days ago.")
        assistant.save(EVENTS, self.now - datetime.timedelta(days=15))
        self.assertEqual(self.error(), "The Sun Peaks events list hasn't updated in 15 days, so I can't say what's on.")
        storage.app_state(refresh.APP_ID).delete(assistant.EVENTS)
        self.assertEqual(self.error(), assistant.LOADING)
        self.refresh_async.assert_called()

    def test_refresh_saves_events_for_the_assistant(self):
        storage.app_state(refresh.APP_ID).delete(assistant.EVENTS)
        self.broker.set_manifest_shares("sunpeaks_events", SHARES)
        with tempfile.TemporaryDirectory() as d:
            refresh.refresh(FakeFetcher(), d, NOW)
        saved = storage.app_state(refresh.APP_ID).get(assistant.EVENTS)
        self.assertEqual(saved["saved"], NOW.isoformat())
        parade = next(e for e in saved["events"] if e["title"] == "Torchlight Parade")
        self.assertEqual(parade["times"], [["2026-12-31T20:00:00-07:00", "2026-12-31T21:00:00-07:00"]])
        market = next(e for e in saved["events"] if e["title"] == "Artisan Market")
        self.assertEqual(market["times"], [["2026-12-11", "2026-12-13"]])
        self.assertEqual(market["price"], "Free")


def _white_contrast(svg):
    """White's contrast on the icon's top gradient stop (WCAG relative luminance)."""
    import re
    hexes = re.findall(r'stop-color="#([0-9A-Fa-f]{6})"', svg)

    def chan(c):
        c = c / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (chan(int(hexes[0][i:i + 2], 16)) for i in (0, 2, 4))
    return 1.05 / (0.2126 * r + 0.7152 * g + 0.0722 * b + 0.05)


class HubIconTests(SimpleTestCase):
    """The catalog's Store and Settings rows show this app by hub/icon.svg (hub #482)."""

    def test_icon_ships_in_the_package_and_follows_the_tile_rules(self):
        from importlib.resources import files
        svg = files("sunpeaks_events").joinpath("static/sunpeaks_events/hub/icon.svg").read_text(encoding="utf-8")
        self.assertIn('viewBox="0 0 64 64"', svg)
        self.assertIn('stroke="#fff"', svg)
        self.assertIn('stroke-width="2.6"', svg)
        self.assertNotIn("<script", svg.lower())
        self.assertGreaterEqual(_white_contrast(svg), 2.0)
