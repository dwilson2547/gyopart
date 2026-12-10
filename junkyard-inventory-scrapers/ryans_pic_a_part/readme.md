https://www.ryanspickapart.com/Home/Inventory

## Parked 2026-12-09

The inventory moved from app.autorecycler.io (elasticsearch feed, which this scraper reads) to
`ario.autorecycler.io/yard/ryans-pick-a-part-detroit`: a Supabase-backed app behind a Vercel bot
checkpoint whose robots.txt disallows `/yard/` for every user agent ("Paid Website Search / embed
product — not for organic indexing"). The new app lists the whole yard (1,374 vehicles on 2026-12-09,
40 per scroll step; the VIN only on a vehicle's detail view), but scraping it would go against
robots.txt, so the scraper is parked and the prod job left suspended. Revisit if the yard offers a
feed or the robots.txt changes.
