#!/usr/bin/env python3
"""Fills in the App Store product page from AppStore/ with the App Store Connect API.

Runs in GitHub Actions (.github/workflows/appstore.yml) with the same API key as the TestFlight
workflow. Standard library only; the token is signed with the openssl command.

What it sets, for the app version that is being prepared (1.0):
  - per language (AppStore/en-US, AppStore/sv): description, keywords, promotional text, and
    support, marketing and privacy policy URLs where the files exist; name and subtitle;
  - the category (Photo & Video);
  - the notes for App Review (AppStore/review_notes.txt);
  - per language, the screenshots for the iPhone 6.9" and 6.3" displays and iPhone Duo
    (AppStore/images/<language>/{iphone-69-,iphone-63-,duo-}*.jpg, else the English ones in
    AppStore/images/), replacing those there when they changed;
  - the newest processed build of this version, if there is one.

It also sets the content rights (no third-party content), a free price and availability in
every territory. Not possible or not wise through the API, left to App Store Connect: the
header and search results images, App Privacy ("Data Not Collected", by an Admin), the age
rating questionnaire, contact details for App Review, and the copyright line.

    python3 scripts/app_store_connect.py --key AuthKey.p8 [--dry-run]
"""
import argparse
import base64
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://api.appstoreconnect.apple.com"
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "AppStore")
LOCALES = {"en-US": "en-US", "sv": "sv"}
# Screenshot sets by the API's display type, and the file names that go in each: the 6.9" iPhone
# (1320 x 2868) is APP_IPHONE_67, the 6.3" one App Store Connect requires (1206 x 2622) is
# APP_IPHONE_61, and iPhone Duo (outer display 1398 x 2034, inner 2853 x 2007) is APP_IPHONE_DUO,
# a type the live API takes though Apple's published specification does not list it yet.
SCREENSHOT_SETS = {"APP_IPHONE_67": "iphone-69-", "APP_IPHONE_61": "iphone-63-", "APP_IPHONE_DUO": "duo-"}
CATEGORY = "PHOTO_AND_VIDEO"
# Version states in which App Store Connect lets the product page be changed.
EDITABLE_STATES = {"PREPARE_FOR_SUBMISSION", "DEVELOPER_REJECTED", "REJECTED", "METADATA_REJECTED", "INVALID_BINARY"}
# The app shows only the user's own photos and videos, and music made for it (CC0).
CONTENT_RIGHTS = "DOES_NOT_USE_THIRD_PARTY_CONTENT"
# Free, in every territory; prices follow the base territory.
BASE_TERRITORY = "SWE"


class ApiError(Exception):
    def __init__(self, status, body):
        super().__init__(f"HTTP {status}: {body[:600]}")
        self.status = status


def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def der_to_raw(der):
    """An ECDSA signature from DER (as openssl writes it) to the 64 bytes JWT expects."""
    assert der[0] == 0x30
    index = 2 if der[1] < 0x80 else 2 + (der[1] & 0x7F)
    numbers = []
    for _ in range(2):
        assert der[index] == 0x02
        length = der[index + 1]
        numbers.append(int.from_bytes(der[index + 2:index + 2 + length], "big"))
        index += 2 + length
    return numbers[0].to_bytes(32, "big") + numbers[1].to_bytes(32, "big")


class Client:
    def __init__(self, key_path, key_id, issuer_id, dry_run):
        self.key_path, self.key_id, self.issuer_id, self.dry_run = key_path, key_id, issuer_id, dry_run
        self._token, self._made = None, 0

    def token(self):
        if self._token and time.time() - self._made < 900:
            return self._token
        now = int(time.time())
        header = b64url(json.dumps({"alg": "ES256", "kid": self.key_id, "typ": "JWT"}).encode())
        payload = b64url(json.dumps({"iss": self.issuer_id, "iat": now, "exp": now + 1150, "aud": "appstoreconnect-v1"}).encode())
        signing_input = f"{header}.{payload}"
        der = subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", self.key_path], input=signing_input.encode(), capture_output=True, check=True
        ).stdout
        self._token, self._made = f"{signing_input}.{b64url(der_to_raw(der))}", time.time()
        return self._token

    def request(self, method, path, body=None, params=None):
        if method != "GET" and self.dry_run:
            print(f"  (dry run) {method} {path}")
            return {}
        url = path if path.startswith("http") else BASE + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token()}", "Content-Type": "application/json",
        })
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                text = response.read()
                return json.loads(text) if text else {}
        except urllib.error.HTTPError as error:
            raise ApiError(error.code, error.read().decode(errors="replace")) from None

    def get(self, path, **params):
        return self.request("GET", path, params=params or None)

    def upload_part(self, operation, data):
        if self.dry_run:
            return
        part = data[operation["offset"]:operation["offset"] + operation["length"]]
        headers = {header["name"]: header["value"] for header in operation.get("requestHeaders", [])}
        request = urllib.request.Request(operation["url"], data=part, method=operation["method"], headers=headers)
        with urllib.request.urlopen(request, timeout=120) as response:
            response.read()


def read(locale_folder, name):
    path = os.path.join(ROOT, locale_folder, name)
    if not os.path.exists(path):
        return None
    text = open(path, encoding="utf-8").read().strip()
    return text or None


def all_pages(api, path, **params):
    """Every item of a listing, following its next links."""
    page = api.get(path, **params)
    items = list(page["data"])
    while page.get("links", {}).get("next"):
        page = api.request("GET", page["links"]["next"])
        items += page["data"]
    return items


def set_free_price(api, app_id):
    """Makes the app free: a price schedule whose one manual price is the base territory's free
    price point. Apple equalizes it to every other territory."""
    page = api.get(f"/v1/apps/{app_id}/appPricePoints", **{"filter[territory]": BASE_TERRITORY, "limit": "200"})
    free = None
    while free is None:
        free = next((point for point in page["data"] if float(point["attributes"].get("customerPrice") or "nan") == 0), None)
        if free is None:
            if not page.get("links", {}).get("next"):
                raise RuntimeError(f"no free price point in {BASE_TERRITORY}")
            page = api.request("GET", page["links"]["next"])
    api.request("POST", "/v1/appPriceSchedules", {
        "data": {
            "type": "appPriceSchedules",
            "relationships": {
                "app": {"data": {"type": "apps", "id": app_id}},
                "baseTerritory": {"data": {"type": "territories", "id": BASE_TERRITORY}},
                "manualPrices": {"data": [{"type": "appPrices", "id": "${free}"}]},
            },
        },
        "included": [{
            "type": "appPrices", "id": "${free}",
            "attributes": {"startDate": None},
            "relationships": {"appPricePoint": {"data": {"type": "appPricePoints", "id": free["id"]}}},
        }],
    })


def make_available(api, app_id):
    """Makes the app available in every territory, and in new ones as Apple adds them, unless
    its availability is already set (then it is left as it is)."""
    try:
        api.get(f"/v1/apps/{app_id}/appAvailabilityV2")
        print("  already set")
        return
    except ApiError as error:
        if error.status != 404:
            raise
    territories = [item["id"] for item in all_pages(api, "/v1/territories", limit="200")]
    api.request("POST", "/v2/appAvailabilities", {
        "data": {
            "type": "appAvailabilities",
            "attributes": {"availableInNewTerritories": True},
            "relationships": {
                "app": {"data": {"type": "apps", "id": app_id}},
                "territoryAvailabilities": {"data": [{"type": "territoryAvailabilities", "id": f"${{{t}}}"} for t in territories]},
            },
        },
        "included": [{
            "type": "territoryAvailabilities", "id": f"${{{t}}}",
            "attributes": {"available": True},
            "relationships": {"territory": {"data": {"type": "territories", "id": t}}},
        } for t in territories],
    })
    print(f"  {len(territories)} territories")


def submit_for_review(api, app_id, version_id):
    """Submits the version for review, once Apple has processed every screenshot of it (new
    ones take a minute or two): a review submission with the version as its item."""
    for _ in range(40):
        waiting = []
        for localization in api.get(f"/v1/appStoreVersions/{version_id}/appStoreVersionLocalizations", limit="50")["data"]:
            for shot_set in api.get(f"/v1/appStoreVersionLocalizations/{localization['id']}/appScreenshotSets", limit="50")["data"]:
                for shot in api.get(f"/v1/appScreenshotSets/{shot_set['id']}/appScreenshots", limit="50")["data"]:
                    state = delivery_state(shot)
                    if state == "FAILED":
                        raise RuntimeError(f"screenshot {shot['attributes'].get('fileName')} was refused")
                    if state != "COMPLETE":
                        waiting.append(shot["attributes"].get("fileName"))
        if not waiting:
            break
        print(f"  waiting for {len(waiting)} screenshots to be processed")
        time.sleep(15)
    else:
        raise RuntimeError("screenshots still being processed; run again with submit")

    open_submissions = api.get("/v1/reviewSubmissions", **{
        "filter[app]": app_id, "filter[platform]": "IOS", "filter[state]": "READY_FOR_REVIEW"})["data"]
    if open_submissions:
        submission = open_submissions[0]
    else:
        submission = api.request("POST", "/v1/reviewSubmissions", {"data": {
            "type": "reviewSubmissions", "attributes": {"platform": "IOS"},
            "relationships": {"app": {"data": {"type": "apps", "id": app_id}}}}})["data"]
    try:
        api.request("POST", "/v1/reviewSubmissionItems", {"data": {
            "type": "reviewSubmissionItems",
            "relationships": {
                "reviewSubmission": {"data": {"type": "reviewSubmissions", "id": submission["id"]}},
                "appStoreVersion": {"data": {"type": "appStoreVersions", "id": version_id}},
            }}})
    except ApiError as error:
        # Already an item of this submission from an earlier run.
        if error.status != 409:
            raise
        print(f"  item already there: {str(error)[:200]}")
    api.request("PATCH", f"/v1/reviewSubmissions/{submission['id']}", {"data": {
        "type": "reviewSubmissions", "id": submission["id"], "attributes": {"submitted": True}}})


def delivery_state(asset):
    return (asset["attributes"].get("assetDeliveryState") or {}).get("state")


def report(api, app_id, version_id):
    """Prints what the version has now, per language: screenshots and app previews, and whether
    Apple has finished processing each (COMPLETE) or refused it (FAILED, with the reason)."""
    app = api.get(f"/v1/apps/{app_id}")["data"]
    print()
    print(f"App Store Connect now (primary language {app['attributes'].get('primaryLocale')}):")
    builds = api.get("/v1/builds", **{"filter[app]": app_id, "sort": "-uploadedDate", "limit": "5", "include": "preReleaseVersion"})
    versions = {item["id"]: item["attributes"].get("version") for item in builds.get("included", []) if item["type"] == "preReleaseVersions"}
    for build in builds["data"]:
        release = (build.get("relationships", {}).get("preReleaseVersion", {}).get("data") or {}).get("id")
        print(f"  build {versions.get(release, '?')} ({build['attributes'].get('version')}): "
              f"{build['attributes'].get('processingState')}, uploaded {build['attributes'].get('uploadedDate')}")
    report_availability(api, app_id)
    report_storefront(app_id)
    report_feedback(api, app_id)
    for localization in api.get(f"/v1/appStoreVersions/{version_id}/appStoreVersionLocalizations", limit="50")["data"]:
        print(f"  {localization['attributes'].get('locale')}:")
        kinds = [
            ("appScreenshotSets", "screenshotDisplayType", "appScreenshots", "screenshots"),
            ("appPreviewSets", "previewType", "appPreviews", "app previews"),
        ]
        for sets_path, type_key, items_path, label in kinds:
            sets = api.get(f"/v1/appStoreVersionLocalizations/{localization['id']}/{sets_path}", limit="50")["data"]
            if not sets:
                print(f"    {label}: none")
            for item_set in sets:
                items = api.get(f"/v1/{sets_path}/{item_set['id']}/{items_path}", limit="50")["data"]
                print(f"    {label} {item_set['attributes'].get(type_key)}: {len(items)}")
                for item in items:
                    attributes = item["attributes"]
                    state = attributes.get("assetDeliveryState") or {}
                    size = attributes.get("imageAsset") or {}
                    dimensions = f" {size.get('width')}x{size.get('height')}" if size else ""
                    problems = [error.get("description") or error.get("code") for error in state.get("errors") or []]
                    print(f"      {attributes.get('fileName')}{dimensions}: {state.get('state')}"
                          + (f" – {'; '.join(map(str, problems))}" if problems else ""))


def report_availability(api, app_id):
    """Prints where the app is on sale and, where it is not, why: Apple's content statuses per
    territory (TRADER_STATUS_NOT_PROVIDED in the EU while the Digital Services Act trader
    status is missing, MISSING_RATING, and so on), Sweden first."""
    try:
        availability = api.get(f"/v1/apps/{app_id}/appAvailabilityV2")["data"]
    except ApiError as error:
        print(f"  availability: {error}")
        return
    print(f"  availability: in new territories too: {availability['attributes'].get('availableInNewTerritories')}")
    page = api.get(f"/v2/appAvailabilities/{availability['id']}/territoryAvailabilities", include="territory", limit="200")
    rows = list(page["data"])
    while page.get("links", {}).get("next"):
        page = api.request("GET", page["links"]["next"])
        rows += page["data"]
    groups = {}
    for row in rows:
        territory = (row.get("relationships", {}).get("territory", {}).get("data") or {}).get("id", "?")
        attributes = row["attributes"]
        statuses = ", ".join(attributes.get("contentStatuses") or []) or "-"
        if territory == BASE_TERRITORY:
            print(f"    {territory}: available {attributes.get('available')}, release date "
                  f"{attributes.get('releaseDate') or '-'}, {statuses}")
        groups.setdefault((attributes.get("available"), statuses), []).append(territory)
    for (available, statuses), territories in sorted(groups.items(), key=lambda item: -len(item[1])):
        print(f"    available {available}, {statuses}: {len(territories)} territories: {' '.join(sorted(territories))}")


def report_storefront(app_id):
    """Prints what the public App Store shows for the app (Apple's lookup service, no key), in
    Sweden and the United States: version, ratings and how many screenshots per device kind."""
    for country in ("se", "us"):
        url = f"https://itunes.apple.com/lookup?id={app_id}&country={country}&entity=software"
        try:
            with urllib.request.urlopen(url, timeout=30) as response:
                results = json.load(response).get("results", [])
        except Exception as error:  # noqa: BLE001 – a report line, not a failure
            print(f"  App Store ({country}): {error}")
            continue
        if not results:
            print(f"  App Store ({country}): not found")
            continue
        app = results[0]
        print(f"  App Store ({country}): version {app.get('version')}, "
              f"{app.get('userRatingCount', 0)} ratings (average {app.get('averageUserRating', '-')}), "
              f"screenshots: iPhone {len(app.get('screenshotUrls') or [])}, "
              f"iPad {len(app.get('ipadScreenshotUrls') or [])}")


def report_feedback(api, app_id):
    """Prints the newest App Store reviews and TestFlight feedback. The repository is public, and
    so are its logs: a review is printed as the App Store shows it, TestFlight feedback without
    the tester's name or e-mail address."""
    try:
        reviews = api.get(f"/v1/apps/{app_id}/customerReviews", sort="-createdDate", limit="50")["data"]
        print(f"  App Store reviews: {len(reviews)}")
    except ApiError as error:
        reviews = []
        print(f"  App Store reviews: {error}")
    for review in reviews:
        attributes = review["attributes"]
        stars = "★" * int(attributes.get("rating") or 0)
        print(f"    {(attributes.get('createdDate') or '')[:10]} {attributes.get('territory') or ''} {stars} "
              f"{attributes.get('title') or ''}")
        for line in (attributes.get("body") or "").splitlines():
            print(f"      {line}")
    for label, path in [("screenshot feedback", "betaFeedbackScreenshotSubmissions"),
                        ("crash feedback", "betaFeedbackCrashSubmissions")]:
        try:
            items = api.get(f"/v1/apps/{app_id}/{path}", limit="50")["data"]
        except ApiError as error:
            print(f"  TestFlight {label}: {error}")
            continue
        print(f"  TestFlight {label}: {len(items)}")
        for item in items:
            attributes = item["attributes"]
            print(f"    {(attributes.get('createdDate') or '')[:10]} {attributes.get('deviceModel') or ''} "
                  f"iOS {attributes.get('osVersion') or '?'}: {attributes.get('comment') or '-'}")


def update_promotional_text(api, version_id):
    """The promotional text is the one field App Store Connect lets change on a released version,
    without a review: sets it from AppStore/<language>/promotional_text.txt where it differs."""
    for localization in api.get(f"/v1/appStoreVersions/{version_id}/appStoreVersionLocalizations", limit="50")["data"]:
        locale = localization["attributes"].get("locale")
        text = read(LOCALES[locale], "promotional_text.txt") if locale in LOCALES else None
        if not text or text == localization["attributes"].get("promotionalText"):
            continue
        try:
            api.request("PATCH", f"/v1/appStoreVersionLocalizations/{localization['id']}", {"data": {
                "type": "appStoreVersionLocalizations", "id": localization["id"],
                "attributes": {"promotionalText": text}}})
            print(f"✓ promotional text ({locale})")
        except ApiError as error:
            print(f"✗ promotional text ({locale}): {error}")


def probe_display_types(api, version_id):
    """Asks the API whether it takes iPhone Duo screenshots: the published specification has no
    type for them yet. A type it refuses leaves nothing behind; one it takes leaves an empty set,
    which the screenshot upload then fills."""
    localizations = api.get(f"/v1/appStoreVersions/{version_id}/appStoreVersionLocalizations", limit="50")["data"]
    localization = next((item for item in localizations if item["attributes"].get("locale") == "en-US"), localizations[0])
    for candidate in ["APP_IPHONE_DUO", "APP_IPHONE_DUO_OUTER", "APP_IPHONE_DUO_INNER", "APP_IPHONE_FOLD", "NOT_A_TYPE"]:
        try:
            created = api.request("POST", "/v1/appScreenshotSets", {"data": {
                "type": "appScreenshotSets", "attributes": {"screenshotDisplayType": candidate},
                "relationships": {"appStoreVersionLocalization": {"data": {
                    "type": "appStoreVersionLocalizations", "id": localization["id"]}}}}})
            print(f"{candidate}: taken ({created.get('data', {}).get('id')})")
        except ApiError as error:
            print(f"{candidate}: {error}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--key", required=True)
    parser.add_argument("--key-id", default=os.environ.get("KEY_ID"))
    parser.add_argument("--issuer-id", default=os.environ.get("ISSUER_ID"))
    parser.add_argument("--bundle-id", default=os.environ.get("BUNDLE_ID", "se.autoklipp.app"))
    parser.add_argument("--version", help="the version to fill in; by default the one being prepared")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--report", action="store_true", help="only report what App Store Connect has")
    parser.add_argument("--probe", action="store_true", help="ask the API which screenshot types it takes")
    parser.add_argument("--new-version", help="create this version in App Store Connect first, unless it exists")
    parser.add_argument("--submit", action="store_true", help="submit the version for review once it is filled in")
    args = parser.parse_args()
    api = Client(args.key, args.key_id, args.issuer_id, args.dry_run)
    done, failed = [], []

    def step(name, action):
        try:
            action()
            done.append(name)
            print(f"✓ {name}")
        except Exception as error:  # noqa: BLE001 – one field failing must not stop the rest
            failed.append(f"{name}: {error}")
            print(f"✗ {name}: {error}")

    apps = api.get("/v1/apps", **{"filter[bundleId]": args.bundle_id})["data"]
    if not apps:
        sys.exit(f"No app with bundle id {args.bundle_id} in App Store Connect.")
    app_id = apps[0]["id"]
    print(f"App {apps[0]['attributes'].get('name')} ({app_id})")

    versions = api.get(f"/v1/apps/{app_id}/appStoreVersions", **{"filter[platform]": "IOS", "limit": "20"})["data"]
    if args.new_version and not args.dry_run:
        if not any(v["attributes"].get("versionString") == args.new_version for v in versions):
            # App Store Connect copies the texts and screenshots of the version before it.
            api.request("POST", "/v1/appStoreVersions", {"data": {
                "type": "appStoreVersions",
                "attributes": {"platform": "IOS", "versionString": args.new_version, "releaseType": "AFTER_APPROVAL"},
                "relationships": {"app": {"data": {"type": "apps", "id": app_id}}}}})
            print(f"Created version {args.new_version}")
            versions = api.get(f"/v1/apps/{app_id}/appStoreVersions", **{"filter[platform]": "IOS", "limit": "20"})["data"]
        args.version = args.new_version

    def state_of(item):
        return item["attributes"].get("appVersionState") or item["attributes"].get("appStoreState")

    if args.version:
        version = next((v for v in versions if v["attributes"].get("versionString") == args.version), None)
    else:
        # The version being prepared; else the newest, which is then only reported on.
        version = next((v for v in versions if state_of(v) in EDITABLE_STATES), versions[0] if versions else None)
    if version is None:
        sys.exit(f"No version {args.version or ''} in App Store Connect; found {[v['attributes'].get('versionString') for v in versions]}.")
    version_id = version["id"]
    version_string = version["attributes"].get("versionString")
    state = state_of(version)
    print(f"Version {version_string} ({version_id}), state {state}")
    if state not in EDITABLE_STATES and not args.probe:
        # Waiting for or in review, or released: App Store Connect locks the page, and changing
        # what it allows (a build, the texts) could pull the version out of review. Nothing is
        # changed until a new version is created in App Store Connect.
        print(f"Version {version_string} is {state}: nothing else is changed. Create the next version in App Store Connect to fill it in.")
        if not args.report:
            update_promotional_text(api, version_id)
        report(api, app_id, version_id)
        return
    if args.probe:
        probe_display_types(api, version_id)
        return
    if args.report:
        report(api, app_id, version_id)
        return

    # Version texts, per language.
    localizations = {item["attributes"]["locale"]: item for item in api.get(
        f"/v1/appStoreVersions/{version_id}/appStoreVersionLocalizations", limit="50")["data"]}
    for locale, folder in LOCALES.items():
        attributes = {key: value for key, value in {
            "description": read(folder, "description.txt"),
            "keywords": read(folder, "keywords.txt"),
            "promotionalText": read(folder, "promotional_text.txt"),
            "supportUrl": read(folder, "support_url.txt"),
            "marketingUrl": read(folder, "marketing_url.txt"),
            # "What's New" for an update; App Store Connect has none for the first version.
            "whatsNew": read(folder, "whats_new.txt") if len(versions) > 1 else None,
        }.items() if value}

        def update_version_texts(locale=locale, attributes=attributes):
            if locale in localizations:
                item = localizations[locale]
                api.request("PATCH", f"/v1/appStoreVersionLocalizations/{item['id']}", {
                    "data": {"type": "appStoreVersionLocalizations", "id": item["id"], "attributes": attributes}})
            else:
                created = api.request("POST", "/v1/appStoreVersionLocalizations", {"data": {
                    "type": "appStoreVersionLocalizations", "attributes": {**attributes, "locale": locale},
                    "relationships": {"appStoreVersion": {"data": {"type": "appStoreVersions", "id": version_id}}}}})
                if created:
                    localizations[locale] = created["data"]
        step(f"texts ({locale}): {', '.join(attributes)}", update_version_texts)

    # Name, subtitle and privacy policy, per language, and the category.
    infos = api.get(f"/v1/apps/{app_id}/appInfos")["data"]
    info = next((i for i in infos if (i["attributes"].get("state") or i["attributes"].get("appStoreState"))
                 not in ("READY_FOR_DISTRIBUTION", "READY_FOR_SALE")), infos[0])
    info_id = info["id"]
    step("category: Photo & Video", lambda: api.request("PATCH", f"/v1/appInfos/{info_id}", {"data": {
        "type": "appInfos", "id": info_id,
        "relationships": {"primaryCategory": {"data": {"type": "appCategories", "id": CATEGORY}}}}}))
    step("content rights: no third-party content", lambda: api.request("PATCH", f"/v1/apps/{app_id}", {"data": {
        "type": "apps", "id": app_id, "attributes": {"contentRightsDeclaration": CONTENT_RIGHTS}}}))
    step("price: free", lambda: set_free_price(api, app_id))
    step("availability: every territory", lambda: make_available(api, app_id))
    info_localizations = {item["attributes"]["locale"]: item for item in api.get(
        f"/v1/appInfos/{info_id}/appInfoLocalizations", limit="50")["data"]}
    for locale, folder in LOCALES.items():
        attributes = {key: value for key, value in {
            "name": read(folder, "name.txt"),
            "subtitle": read(folder, "subtitle.txt"),
            "privacyPolicyUrl": read(folder, "privacy_policy_url.txt"),
        }.items() if value}
        existing = info_localizations.get(locale)
        if existing and existing["attributes"].get("name") == attributes.get("name"):
            attributes.pop("name")  # unchanged; a name taken by another app would fail the rest

        def update_app_info(locale=locale, attributes=attributes, existing=existing):
            if existing:
                api.request("PATCH", f"/v1/appInfoLocalizations/{existing['id']}", {
                    "data": {"type": "appInfoLocalizations", "id": existing["id"], "attributes": attributes}})
            else:
                api.request("POST", "/v1/appInfoLocalizations", {"data": {
                    "type": "appInfoLocalizations", "attributes": {**attributes, "locale": locale},
                    "relationships": {"appInfo": {"data": {"type": "appInfos", "id": info_id}}}}})
        step(f"app info ({locale}): {', '.join(attributes)}", update_app_info)

    # Notes for App Review.
    notes = read("", "review_notes.txt")
    if notes:
        def update_review_notes():
            try:
                detail = api.get(f"/v1/appStoreVersions/{version_id}/appStoreReviewDetail").get("data")
            except ApiError as error:
                if error.status != 404:
                    raise
                detail = None
            # Apple keeps the App Review details only together with the contact's name, phone and
            # e-mail, which are the developer's own and are not kept in the repository.
            missing_contact = RuntimeError(
                "fill in the contact details under App Review Information in App Store Connect "
                "first, then run this again (or paste review_notes.txt there)")
            if not detail:
                raise missing_contact
            try:
                api.request("PATCH", f"/v1/appStoreReviewDetails/{detail['id']}", {"data": {
                    "type": "appStoreReviewDetails", "id": detail["id"],
                    "attributes": {"notes": notes, "demoAccountRequired": False}}})
            except ApiError as error:
                if error.status == 409 and "contact" in str(error):
                    raise missing_contact from error
                raise
        step("App Review notes", update_review_notes)

    # Screenshots, per language: AppStore/images/<language>/ where it has them (Swedish, the
    # primary language), else the English ones in AppStore/images/.
    images_folder = os.path.join(ROOT, "images")

    def files(folder, prefix):
        return sorted(name for name in os.listdir(folder) if name.startswith(prefix)) if os.path.isdir(folder) else []

    def upload_set(localization_id, display_type, folder, names):
        sets = api.get(f"/v1/appStoreVersionLocalizations/{localization_id}/appScreenshotSets", limit="50")["data"]
        shot_set = next((s for s in sets if s["attributes"].get("screenshotDisplayType") == display_type), None)
        if shot_set is None:
            shot_set = api.request("POST", "/v1/appScreenshotSets", {"data": {
                "type": "appScreenshotSets", "attributes": {"screenshotDisplayType": display_type},
                "relationships": {"appStoreVersionLocalization": {"data": {
                    "type": "appStoreVersionLocalizations", "id": localization_id}}}}}).get("data")
            if shot_set is None:  # dry run
                return
        else:
            existing = api.get(f"/v1/appScreenshotSets/{shot_set['id']}/appScreenshots", limit="50")["data"]
            wanted = [(name, hashlib.md5(open(os.path.join(folder, name), "rb").read()).hexdigest()) for name in names]
            there = [(old["attributes"].get("fileName"), old["attributes"].get("sourceFileChecksum")) for old in existing]
            processed = all(delivery_state(old) == "COMPLETE" for old in existing)
            if there == wanted and processed:
                print("  unchanged")
                return
            for old in existing:
                print(f"  replacing {old['attributes'].get('fileName')} ({delivery_state(old)})")
                api.request("DELETE", f"/v1/appScreenshots/{old['id']}")
        for name in names:
            data = open(os.path.join(folder, name), "rb").read()
            reserved = api.request("POST", "/v1/appScreenshots", {"data": {
                "type": "appScreenshots", "attributes": {"fileName": name, "fileSize": len(data)},
                "relationships": {"appScreenshotSet": {"data": {"type": "appScreenshotSets", "id": shot_set["id"]}}}}})
            if not reserved:
                continue
            shot = reserved["data"]
            for operation in shot["attributes"].get("uploadOperations") or []:
                api.upload_part(operation, data)
            api.request("PATCH", f"/v1/appScreenshots/{shot['id']}", {"data": {
                "type": "appScreenshots", "id": shot["id"],
                "attributes": {"uploaded": True, "sourceFileChecksum": hashlib.md5(data).hexdigest()}}})
            print(f"  uploaded {name} ({len(data) // 1024} KB)")

    any_screenshots = False
    for locale, folder_name in LOCALES.items():
        if locale not in localizations:
            continue
        own = os.path.join(images_folder, folder_name)
        for display_type, prefix in SCREENSHOT_SETS.items():
            folder = own if files(own, prefix) else images_folder
            names = files(folder, prefix)
            if not names:
                continue
            any_screenshots = True
            source = os.path.relpath(folder, ROOT)
            step(f"screenshots ({locale}, {display_type}): {len(names)} from {source}",
                 lambda localization_id=localizations[locale]["id"], display_type=display_type, folder=folder, names=names:
                 upload_set(localization_id, display_type, folder, names))
    if not any_screenshots:
        print("– no screenshots in AppStore/images yet")

    # The newest processed build of this version.
    def attach_build():
        builds = api.get("/v1/builds", **{
            "filter[app]": app_id, "filter[preReleaseVersion.version]": version_string,
            "filter[processingState]": "VALID", "sort": "-uploadedDate", "limit": "1"})["data"]
        if not builds:
            raise RuntimeError(f"no processed build of {version_string} yet; run TestFlight and try again")
        build = builds[0]
        api.request("PATCH", f"/v1/appStoreVersions/{version_id}/relationships/build", {
            "data": {"type": "builds", "id": build["id"]}})
        print(f"  build {build['attributes'].get('version')}")
    step("build", attach_build)

    if args.submit and not args.dry_run:
        if failed:
            print("Not submitted for review: a step above failed.")
        else:
            step("submitted for review", lambda: submit_for_review(api, app_id, version_id))

    if not args.dry_run:
        try:
            report(api, app_id, version_id)
        except ApiError as error:
            print(f"(no report: {error})")
    print()
    print(f"Done: {len(done)}, failed: {len(failed)}")
    for item in failed:
        print(f"  ✗ {item}")
    print("Still in App Store Connect by hand: header and search results images, App Privacy")
    print("(an Admin), age rating, App Review contact details, copyright.")
    if not args.dry_run and len(failed) > len(done):
        sys.exit(1)


if __name__ == "__main__":
    main()
