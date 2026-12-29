---
title: cfsolver is a paid third-party solving service, not a local solver — and the home IP needs no solving
date: 2026-12-29
tags: cloudflare,parts-direct,cfsolver,egress
source: automotive/gyopart/docs/issues/2026_12_28_parts_direct_vehicle_moved_into_session.md
---

cfsolver (PyPI 1.1.6, wheel inspected 2026-12-29) is a client for the paid CloudFlyer challenge-solving service (solver.zetx.site), not a local solver like cloudscraper: solving needs an API key and account balance, runs through their LinkSocks tunnel, and the service mints the cf_clearance cookies and JA3/UA fingerprints; the GitHub repo linked from PyPI 404s and the package is alpha. Measured 2026-12-29 from the home IP: plain curl_cffi chrome impersonation got HTTP 200 with the real storefront HTML from gmpartsdirect.com and oemfordpart.com, no challenge page — confirming the 2026-12-28 issue's measurement that the Turnstile challenge follows the VPN exit IP, not the browser. Owner decision 2026-12-29: skipped, no paid third party in the scrape path; prod's blocker is the exit IP, so egress-side fixes fit the measured cause better than a solver.
