#!/usr/bin/env python3
"""Read-only audit of the App Store presence: what App Store Connect has for the app now.

Only GET requests. Prints the app info, age rating, versions, the live version's texts, its
build and SDK, crash and hang signatures, review submissions, ratings and whether the URLs work.
Contact details for App Review are only reported as set or not set: the logs are public.

    python3 scripts/app_store_audit.py --key AuthKey.p8
"""
import argparse
import os
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from app_store_connect import ApiError, Client, all_pages  # noqa: E402


def section(name, action):
    print(f"\n=== {name}")
    try:
        action()
    except ApiError as error:
        print(f"  ({error})")
    except Exception as error:  # noqa: BLE001 - one section failing should not stop the rest
        print(f"  ({type(error).__name__}: {error})")


def show(attributes, skip=()):
    for key, value in sorted(attributes.items()):
        if key in skip or value in (None, "", [], {}):
            continue
        text = str(value)
        if "\n" in text or len(text) > 160:
            print(f"  {key} ({len(text)} chars):")
            for line in text.splitlines():
                print(f"    | {line}")
        else:
            print(f"  {key}: {text}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--key", required=True)
    args = parser.parse_args()
    api = Client(args.key, os.environ["KEY_ID"], os.environ["ISSUER_ID"], dry_run=True)
    bundle = os.environ.get("BUNDLE_ID", "se.autoklipp.app")
    app = api.get("/v1/apps", **{"filter[bundleId]": bundle})["data"][0]
    app_id = app["id"]
    state = {}

    section("App", lambda: show(app["attributes"]))

    def app_infos():
        for info in api.get(f"/v1/apps/{app_id}/appInfos")["data"]:
            print(f"-- appInfo {info['id']}")
            show(info["attributes"])
            for rel in ("primaryCategory", "secondaryCategory"):
                try:
                    data = api.get(f"/v1/appInfos/{info['id']}/{rel}")["data"]
                    print(f"  {rel}: {data['id'] if data else '-'}")
                except ApiError as error:
                    print(f"  {rel}: ({error.status})")
            for loc in api.get(f"/v1/appInfos/{info['id']}/appInfoLocalizations")["data"]:
                print(f"  [{loc['attributes'].get('locale')}]")
                show(loc["attributes"])
            try:
                decl = api.get(f"/v1/appInfos/{info['id']}/ageRatingDeclaration")["data"]
                print("  ageRatingDeclaration:")
                show(decl["attributes"])
            except ApiError as error:
                print(f"  ageRatingDeclaration: ({error.status})")
    section("App info, categories, age rating", app_infos)

    def versions():
        items = api.get(f"/v1/apps/{app_id}/appStoreVersions", limit="10")["data"]
        for v in items:
            a = v["attributes"]
            print(f"  {a.get('platform')} {a.get('versionString')}: {a.get('appStoreState')} / {a.get('appVersionState')}, "
                  f"release {a.get('releaseType')}, created {a.get('createdDate')}, copyright {a.get('copyright')!r}")
        live = [v for v in items if v["attributes"].get("appStoreState") == "READY_FOR_SALE"]
        state["version"] = (live or items)[0]
    section("Versions", versions)

    def live_version():
        v = state["version"]
        print(f"  version {v['attributes'].get('versionString')} ({v['id']})")
        for loc in api.get(f"/v1/appStoreVersions/{v['id']}/appStoreVersionLocalizations", limit="50")["data"]:
            print(f"-- [{loc['attributes'].get('locale')}]")
            show(loc["attributes"])
            kw = loc["attributes"].get("keywords") or ""
            print(f"  keywords length: {len(kw)} of 100")
        try:
            detail = api.get(f"/v1/appStoreVersions/{v['id']}/appStoreReviewDetail")["data"]
            a = detail["attributes"]
            print("  review detail: " + ", ".join(f"{k} {'set' if a.get(k) else 'not set'}" for k in sorted(a)))
        except ApiError as error:
            print(f"  review detail: ({error.status})")
        try:
            phased = api.get(f"/v1/appStoreVersions/{v['id']}/appStoreVersionPhasedRelease")["data"]
            print(f"  phased release: {phased['attributes'] if phased else 'none'}")
        except ApiError as error:
            print(f"  phased release: ({error.status})")
    section("Live version texts", live_version)

    def builds():
        items = api.get("/v1/builds", **{"filter[app]": app_id, "sort": "-uploadedDate", "limit": "6"})["data"]
        state["builds"] = items
        for b in items:
            a = b["attributes"]
            print(f"  build {a.get('version')}: {a.get('processingState')}, uploaded {a.get('uploadedDate')}, "
                  f"min iOS {a.get('minOsVersion')}, expires {a.get('expirationDate')}, expired {a.get('expired')}, "
                  f"encryption {a.get('usesNonExemptEncryption')}")
            try:
                for bb in api.get(f"/v1/builds/{b['id']}/buildBundles")["data"]:
                    ba = bb["attributes"]
                    print(f"    bundle {ba.get('bundleId')}: sdk {ba.get('sdkBuild')}, platform {ba.get('platformBuild')}, "
                          
                          f"min {ba.get('minimumOsVersion') or '-'}, supported {ba.get('supportedArchitectures')}, "
                          f"includesSymbols {ba.get('includesSymbols')}, fileName {ba.get('fileName')}")
            except ApiError as error:
                print(f"    bundles: ({error.status})")
    section("Builds and SDK", builds)

    def diagnostics():
        for b in state.get("builds", [])[:4]:
            for kind in ("HANGS", "DISK_WRITES", "LAUNCHES"):
                try:
                    sigs = api.get(f"/v1/builds/{b['id']}/diagnosticSignatures",
                                   **{"filter[diagnosticType]": kind, "limit": "20"})["data"]
                except ApiError as error:
                    print(f"  build {b['attributes'].get('version')} {kind}: ({error.status})")
                    continue
                print(f"  build {b['attributes'].get('version')} {kind}: {len(sigs)} signatures")
                for s in sigs:
                    a = s["attributes"]
                    print(f"    weight {a.get('weight')}: {a.get('signature')}")
    section("Hangs, disk writes, slow launches (Xcode Organizer data)", diagnostics)

    def submissions():
        for s in api.get("/v1/reviewSubmissions", **{"filter[app]": app_id, "limit": "10"})["data"]:
            a = s["attributes"]
            print(f"  {a.get('submittedDate')}: {a.get('state')} ({a.get('platform')})")
    section("Review submissions", submissions)

    def reviews():
        try:
            summ = api.get(f"/v1/apps/{app_id}/customerReviewSummarizations", **{"filter[platform]": "IOS"})
            print(f"  summaries: {len(summ.get('data', []))}")
        except ApiError:
            pass
        items = all_pages(api, f"/v1/apps/{app_id}/customerReviews", sort="-createdDate", limit="200")
        print(f"  written reviews: {len(items)}")
        for r in items[:30]:
            a = r["attributes"]
            print(f"  {(a.get('createdDate') or '')[:10]} {a.get('territory')} {a.get('rating')}/5 {a.get('title') or ''}: "
                  f"{(a.get('body') or '').replace(chr(10), ' ')[:300]}")
    section("Customer reviews", reviews)

    def storefront():
        import json
        for country in ("se", "us", "gb", "de", "no", "dk", "fi"):
            with urllib.request.urlopen(f"https://itunes.apple.com/lookup?id={app_id}&country={country}", timeout=30) as resp:
                results = json.load(resp).get("results", [])
            if not results:
                print(f"  {country}: not found")
                continue
            a = results[0]
            print(f"  {country}: {a.get('version')} released {a.get('currentVersionReleaseDate')}, "
                  f"{a.get('userRatingCount', 0)} ratings avg {a.get('averageUserRating', '-')}, "
                  f"age {a.get('contentAdvisoryRating')}, min iOS {a.get('minimumOsVersion')}, "
                  f"size {int(a.get('fileSizeBytes') or 0) // 1_000_000} MB, genres {a.get('genres')}, "
                  f"iPhone shots {len(a.get('screenshotUrls') or [])}, iPad shots {len(a.get('ipadScreenshotUrls') or [])}, "
                  f"languages {a.get('languageCodesISO2A')}, url {a.get('trackViewUrl')}")
            if country == "se":
                print(f"  devices: {len(a.get('supportedDevices') or [])} incl. iPad: "
                      f"{any('iPad' in d for d in a.get('supportedDevices') or [])}")
                print(f"  seller {a.get('sellerName')}, sellerUrl {a.get('sellerUrl')}")
    section("Public App Store", storefront)

    def urls():
        seen = set()
        root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "AppStore")
        for loc in ("en-US", "sv"):
            for name in ("privacy_policy_url.txt", "support_url.txt", "marketing_url.txt"):
                path = os.path.join(root, loc, name)
                if os.path.exists(path):
                    seen.add(open(path).read().strip())
        for url in sorted(seen):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, method="GET"), timeout=30) as resp:
                    print(f"  {resp.status} {url}")
            except Exception as error:  # noqa: BLE001
                print(f"  FAIL {url}: {error}")
    section("URLs in AppStore/", urls)


if __name__ == "__main__":
    main()
