# Labeling guide: is a cross-domain move the same business?

Each item is one roaster in the registry (`roaster_id`, its own domain) and the **target**: the host its home page
redirected to, which is on another domain (not `www.`, nor a subdomain, of the roaster's own). The question:

> **Is the target the online home of the same coffee business as the roaster?**

Answer from the item's stored data only: the roaster's name, city and state; the hosts themselves; the product
titles, vendors and product types the crawl stored under each host; the last fetch's outcome. Never open, fetch or
look up either site, and never search the web. If the stored data can't tell, say `unsure`.

## same

The target is where this business, or its direct successor, now sells or presents itself:

- a rebrand or a new domain of the same business (coastalcoffeecollective.com → roomservicecoffee.com when the
  products under the target are a coffee roaster's and nothing points elsewhere);
- a parent brand or the roastery behind a cafe, when the roaster listed is that cafe or that brand's own site (the
  name, the town, or the products tie them);
- an acquisition where the old domain now forwards to the buyer, whose products carry on the roaster's coffees or
  name;
- the business's own store on a platform subdomain (name.square.site, name.myshopify.com) when the name matches.

Evidence that supports `same`: the target's name or host shares a distinctive word with the roaster's name;
products under the target are coffee (or a cafe's menu) whose vendor is the roaster's name or the target's name;
products under the roaster's own host and under the target overlap.

## not

The target is not this business:

- a domain taken over after it lapsed: gambling, adult, pharmacy, loans, SEO or link farms, unrelated blogs or news,
  hotels, other trades;
- a parked, for-sale or registrar page; a platform's own home page (shopify.com, wix.com, squarespace.com);
- a social, listing, delivery or directory page (facebook.com, yelp.com, doordash.com), even if it is about this
  roaster: it is not the business's own store;
- a different coffee business with no sign of a rebrand, merger or ownership link (a redirect to a big chain or a
  marketplace, or to another roaster in another town).

Evidence that supports `not`: the target's host has nothing to do with the roaster's name and no products were stored
under it; the products under it aren't coffee or food; the vendors are another company; the TLD or language doesn't
fit a US roaster (a .game, .ec or .ru site for a Texas roaster).

## unsure

The data can't decide: an unrelated-looking host with no stored products under it, where a rebrand is as likely as a
takeover; or products under the target that could be either. Say what would settle it. The third labeler settles an
`unsure` like any other disagreement; one still unsure after that is scored as `not` (holding it costs a confirmation,
admitting it could publish a stranger's site).

## Output

One record per item: `{"key": "<roaster_id>", "label": "same" | "not" | "unsure", "why": "<one short sentence>"}`.
Don't quote product titles in `why`; name the evidence's kind ("coffee under the target, vendor matches name").

## Who labels

Two labelers, independently, each seeing only the items and this guide (no predictions, no other labels). A third
labeler sees the items, this guide and both labels with their reasons for the items where the two differ (or either
is `unsure`) and gives the final label.
