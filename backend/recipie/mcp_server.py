"""MCP server: lets Claude read, write and check recipes.

Runs as its own process (its own systemd unit and port) next to the web app,
sharing the SQLite file. Tools write through the same `db` functions the sync
endpoint uses, so a recipe Claude saves reaches every phone on its next sync.
"""

from __future__ import annotations

import argparse
import os

from grocy_mcp.mcpserver import MCPServer

from . import books, categories, cookable, db, events, pantry, shares
from .models import EventDoc, RecipeDoc

INSTRUCTIONS = """\
The household recipe book. Recipes saved here show up in the Recipie app on
the user's phone, which works offline in the kitchen.

Only save, change or delete a recipe when the user asks for it. Talking about
a recipe is not an instruction to store it.

The recipe list's categories (get_categories) are tags with a place in its
row: a recipe is in "Rice cooker" when it has the tag "rice cooker". When
saving a recipe, give it the tags of the categories it belongs to.

Archived recipes are put away: kept, but left out of list_recipes and
whats_cookable, and not to be suggested. archive_recipe puts one away or
brings it back, only when asked.

When saving, structure it for cooking: one ingredient per line; steps short enough to read from across the counter; a timer_seconds on
any step that waits ("simmer 20 minutes" -> 1200).

Baking recipes (tagged "baking") are planned from their steps, so give each
step a kind: prep (done ahead, waiting on its own: butter and eggs out to room
temperature), active (hands on: mix, fold, fill the tins), passive (waiting
while it happens: in the oven, resting), or setting (after it's done, before
it can go: overnight on the rack, in the fridge). Set oven: true on every step
that occupies the oven, including cooling in a switched-off oven. Give minutes
where the length isn't a timer: an active step's honest estimate, or an
overnight setting that shouldn't ring (cool overnight -> minutes 480, no
timer). Other recipes may have kinds too; never invent them for a recipe you
are only reading.

Give every ingredient two measures, both shown in the app: its weight in grams
as amount + unit "g", and the measure a cook would use in the kitchen as
alt_amount + alt_unit: tsp, tbsp or cup for spices, pastes, oils and powders;
a count for things you count (eggs: alt_amount 13, alt_unit ""; onions: 9,
"medium"; garlic: 6, "cloves"). Convert carefully with realistic densities
(e.g. turmeric ~3 g/tsp, oil ~14 g/tbsp, fine salt ~6 g/tsp, a medium onion
~150 g) and round to what a spoon can hold (¼, ½, ¾). Skip alt for things
that are only ever weighed, and skip both for "to taste".

Give every step its ingredient_ids: the ingredients that step uses. Cook mode
shows one step at a time with those ingredients' measurements under it, so a
step without them leaves the cook scrolling back to the list. You may give
ingredients short ids of your own ("onions", "oil-masala"), unique within the
recipe, and reference those; when editing, keep the ids get_recipe returned.

Give every ingredient a role. This drives the green/yellow/red badge:
- main: the dish does not exist without it (chicken in chicken curry, rice in
  a biryani). Missing it means the recipe cannot be cooked.
- minor: needed but workable around (coconut oil, curry leaves, an onion).
  One or two missing shows yellow.
- optional: garnish or "if you have it". Never counts.
Add substitutes where a real cook would swap (coconut oil -> ghee, any
neutral oil).

Link ingredients to the pantry so availability can be checked: call
find_pantry_products and put the matches in grocy_product_ids (substitutes
have the same field). The pantry keeps each pack size or variety as its own
product ("White Onions, 2 kg" and "White Onions, 5 kg"; "Potatoes, organic"
and "Potatoes, 5 kg"), so link every product that would do for the
ingredient, in stock or not. Any one in stock counts; linking only one makes
the recipe say "out" whenever the other pack is the one in the cupboard. A
genuinely different thing (red onions for white) is a substitute, not another
link.

Leave salt, water and similar unlinked; unlinked minor ingredients are assumed
to be in the kitchen. Always try to link main ingredients: an unlinked main
ingredient leaves the badge grey ("can't tell").

When a recipe needs something done hours before cooking (soak the chickpeas
overnight, thaw the meat, marinate), set prep_ahead: a short note and
hours_before. Mealplan reminds the evening before a day it's planned. Leave it
empty for anything done while cooking.

To change an existing recipe, get_recipe first and send the whole recipe back
with your edits; save_recipe replaces it. Pass the rev you read as
expected_rev so an edit made on the phone in the meantime is not overwritten.

A recipe can be sent to someone outside the household with share_recipe: it
gives a link that opens without a login, read only. Only when asked; a recipe
has no link until then.

The whole book can be shared with a friend with share_book: a link of their
own, named for them, that opens every recipe that isn't archived (with
photos), read only and without a login. Only when asked. list_book_links
shows the links that exist.

Events are menus cooked for other people, over one or more days, with a
shopping list shared through a link that needs no login (the volunteers
cooking have no accounts). Only create or change one when asked. When given a
pasted menu:
- One Day per day, with its headcount: recipe quantities on the shopping list
  are scaled from the recipe's servings to it. Ask for headcounts if missing.
- Match each dish to the book with list_recipes and set recipe_id. With no
  match, keep the dish as plain text (name + description), and offer to save
  a recipe for it; don't save one unless asked. Typed-in quantities for a
  dish go in extra_ingredients, in event amounts (not scaled).
- "Already made" or bought in -> status "already_made" (adds nothing to the
  list). "Anish, low effort" -> assignee "Anish", effort "low".
- Diet and allergen lines ("All vegetarian", "Contains dairy: pulissery")
  go in dietary_notes, word for word.
The pantry (Grocy) is not used for events: they're cooked in another kitchen.
Give the user the share_url from save_event. To change an event, get_event
first and send the whole event back with expected_rev, keeping the day and
dish ids (ticks and notes hang off them).
"""


def _summary(row: dict, stock) -> dict:
    doc = row["doc"]
    verdict = cookable.assess(doc, stock)
    out = {"id": row["id"], "title": doc["title"], "tags": doc.get("tags", []), "cookable": verdict["status"]}
    for key in ("missing_main", "missing", "swaps", "untracked_main"):
        if verdict[key]:
            out[key] = verdict[key]
    return out


def _find(id_or_title: str) -> dict:
    row = db.get(id_or_title)
    if row:
        return row
    q = id_or_title.casefold().strip()
    rows = db.list_live()
    exact = [r for r in rows if r["doc"]["title"].casefold() == q]
    hits = exact or [r for r in rows if q in r["doc"]["title"].casefold()]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise ValueError(f"No recipe matches {id_or_title!r}. Call list_recipes to see what exists.")
    titles = ", ".join(r["doc"]["title"] for r in hits[:10])
    raise ValueError(f"{len(hits)} recipes match {id_or_title!r}: {titles}. Ask which one, then use its id.")


def register(mcp: MCPServer) -> MCPServer:
    @mcp.tool()
    def list_recipes(query: str = "", tag: str = "", cookable_only: bool = False, include_archived: bool = False) -> list[dict]:
        """List recipes with whether each can be cooked from the pantry right now.

        cookable: ready (everything there), almost (1-2 minor items missing or a
        main ingredient covered by a substitute), no (a main ingredient missing,
        or 3+ items), unknown (a main ingredient isn't linked to the pantry).
        Filters: query matches title, tags and ingredient names; cookable_only
        keeps ready and almost. Archived recipes (put away by the household) are
        left out unless include_archived; don't suggest them.
        """
        stock = pantry.stock()
        q, t = query.casefold().strip(), tag.casefold().strip()
        out = []
        for row in db.list_live():
            doc = row["doc"]
            if doc.get("archived") and not include_archived:
                continue
            hay = " ".join([doc["title"], *doc.get("tags", []), *(i["name"] for i in doc.get("ingredients", []))]).casefold()
            if q and q not in hay:
                continue
            if t and t not in (x.casefold() for x in doc.get("tags", [])):
                continue
            s = _summary(row, stock)
            if doc.get("archived"):
                s["archived"] = True
            if cookable_only and s["cookable"] not in ("ready", "almost"):
                continue
            out.append(s)
        return out

    @mcp.tool()
    def get_recipe(id_or_title: str) -> dict:
        """The full recipe, its rev (pass it back as expected_rev when saving
        an edit), and what is missing from the pantry for it."""
        row = _find(id_or_title)
        return {"id": row["id"], "rev": row["rev"], "updated_at": row["updated_at"],
                "recipe": row["doc"], "pantry_check": cookable.assess(row["doc"], pantry.stock())}

    @mcp.tool()
    def save_recipe(recipe: RecipeDoc, id: str | None = None, expected_rev: int | None = None) -> dict:
        """Create a recipe, or replace an existing one when id is given.

        Only call this when the user has asked to save or change a recipe.
        Replacing sends the whole recipe: anything left out is removed. With
        expected_rev, the save is refused if the recipe changed since it was
        read (e.g. edited on the phone); re-read it and merge.
        """
        if id is not None and db.get(id, include_deleted=True) is None:
            raise ValueError(f"No recipe has id {id!r}. Omit id to create a new one.")
        try:
            row = db.save(recipe, recipe_id=id, base_rev=expected_rev, user="claude")
        except db.Conflict as c:
            raise ValueError(
                f"Not saved: the recipe is at rev {c.current['rev']}, not {expected_rev}. "
                "Someone edited it since you read it. Call get_recipe, merge, and save again."
            ) from None
        return {"id": row["id"], "rev": row["rev"], "title": row["doc"]["title"],
                "pantry_check": cookable.assess(row["doc"], pantry.stock())}

    @mcp.tool()
    def delete_recipe(id: str) -> dict:
        """Delete a recipe. Only when the user asks. It can be restored with restore_recipe."""
        row = db.delete(id, user="claude")
        if row is None:
            raise ValueError(f"No recipe has id {id!r}.")
        return {"deleted": row["id"], "title": row["doc"]["title"]}

    @mcp.tool()
    def restore_recipe(id: str) -> dict:
        """Bring back a deleted recipe."""
        row = db.get(id, include_deleted=True)
        if row is None:
            raise ValueError(f"No recipe has id {id!r}.")
        row = db.save(row["doc"], recipe_id=id, user="claude")
        return {"restored": row["id"], "title": row["doc"]["title"]}

    @mcp.tool()
    def get_categories() -> list[str]:
        """The household's recipe categories, the row of kinds on the recipe list.
        A recipe is in a category when it has the tag of the same name."""
        return categories.get()

    @mcp.tool()
    def set_categories(names: list[str]) -> list[str]:
        """Replace the category list (in the order given). Only when asked. To
        put a recipe in a category, add the category's name to its tags."""
        return categories.put(names)

    @mcp.tool()
    def archive_recipe(id: str, archived: bool = True) -> dict:
        """Put a recipe away (archived=true) or bring it back (false). An
        archived recipe is kept but leaves the list and suggestions. Only when asked."""
        row = db.get(id)
        if row is None:
            raise ValueError(f"No recipe has id {id!r}. Use the id from list_recipes(include_archived=True).")
        doc = {**row["doc"], "archived": archived}
        row = db.save(RecipeDoc.model_validate(doc), recipe_id=id, base_rev=row["rev"], user="claude")
        return {"id": row["id"], "title": row["doc"]["title"], "archived": row["doc"]["archived"]}

    @mcp.tool()
    def share_recipe(id: str, enabled: bool | None = None, rotate: bool = False) -> dict:
        """Get a link to one recipe that opens without a login, for sending to
        someone outside the household. They can read it and cook from it, not
        change it, and they see later edits. Calling it makes the link if there
        is none. enabled=false switches it off; rotate=true replaces it (the old
        link stops at once). Only when asked."""
        row = db.get(id)
        if row is None:
            raise ValueError(f"No recipe has id {id!r}. Use the id from list_recipes.")
        s = shares.set_share(id, enabled=enabled, rotate=rotate)
        return {"id": id, "title": row["doc"]["title"], "share_enabled": s["enabled"], "share_url": s["url"]}

    @mcp.tool()
    def list_book_links() -> list[dict]:
        """The links that share the whole book, one per friend: name, url, and
        whether it's switched on."""
        return [{k: x[k] for k in ("id", "name", "enabled", "url", "created_at")} for x in books.listing()]

    @mcp.tool()
    def share_book(friend: str = "", id: str = "", enabled: bool | None = None, rotate: bool = False,
                   remove: bool = False) -> dict:
        """Share the whole recipe book with someone outside the household: every
        recipe that isn't archived, with photos, read only, no login, and later
        additions and edits show on it. Each friend gets their own link.

        With friend (and no id): make a new link for that person, named for
        them. With id (from list_book_links): enabled=false switches it off,
        true back on; rotate=true replaces it (the old link stops at once);
        friend renames it;
        remove=true deletes the link. Only when asked."""
        if id:
            if remove:
                books.remove(id)
                return {"id": id, "removed": True}
            link = books.update(id, enabled=enabled, rotate=rotate, name=friend or None)
        else:
            if not friend.strip():
                raise ValueError("Say who the link is for (friend), or pass the id of an existing link.")
            link = books.create(friend, user="claude")
        return {k: link[k] for k in ("id", "name", "enabled", "url")}

    @mcp.tool()
    def whats_cookable() -> dict:
        """Recipes grouped by whether they can be cooked tonight, with what is missing."""
        stock = pantry.stock()
        groups: dict[str, list] = {"ready": [], "almost": [], "no": [], "unknown": []}
        for row in db.list_live():
            if row["doc"].get("archived"):
                continue
            s = _summary(row, stock)
            groups[s.pop("cookable")].append(s)
        snap = pantry.snapshot()
        return {"pantry_checked_at": snap["fetched_at"], "pantry_stale": snap["stale"], **groups}

    @mcp.tool()
    def find_pantry_products(query: str) -> list[dict]:
        """Search Grocy products by name, to link an ingredient (grocy_product_ids).

        Includes products that are out of stock. Link every pack size that
        matches, in stock or not: any one in stock counts, and linking the
        empty ones too is how the badge stays right after the next shop.
        Search the plain word ("onion", "potato") to see every variant.
        """
        return pantry.search(query)

    @mcp.tool()
    def list_events() -> list[dict]:
        """Events (menus for cooking for others), newest first, with their share links."""
        return [{"id": e["id"], "title": e["doc"]["title"],
                 "days": [d["label"] for d in e["doc"]["days"]],
                 "share_url": events.share_url(e) if e["share_enabled"] else None}
                for e in events.list_live()]

    @mcp.tool()
    def get_event(id_or_title: str) -> dict:
        """The full event, its rev (pass it back as expected_rev), share link, and
        shopping list as it stands, with what's been ticked off and the notes."""
        v = events.view(_find_event(id_or_title), public=False)
        v["event"] = v.pop("doc")
        return v

    @mcp.tool()
    def save_event(event: EventDoc, id: str | None = None, expected_rev: int | None = None) -> dict:
        """Create an event, or replace an existing one when id is given.

        Only when the user has asked. Replacing sends the whole event: days or
        dishes left out are removed, and ticks and notes on removed dishes go
        with them. Returns the share link, which opens without a login.
        """
        if id is not None and events.get(id) is None:
            raise ValueError(f"No event has id {id!r}. Omit id to create a new one.")
        unknown = [d.name for day in event.days for d in day.dishes if d.recipe_id and db.get(d.recipe_id) is None]
        if unknown:
            raise ValueError(f"These dishes link recipe ids that aren't in the book: {', '.join(unknown)}. "
                             "Use the id from list_recipes, or leave recipe_id empty.")
        try:
            row = events.save(event, event_id=id, base_rev=expected_rev, user="claude")
        except db.Conflict as c:
            raise ValueError(
                f"Not saved: the event is at rev {c.current.get('rev')}, not {expected_rev}. "
                "Someone edited it since you read it. Call get_event, merge, and save again."
            ) from None
        v = events.view(row, public=False)
        return {"id": row["id"], "rev": row["rev"], "title": row["doc"]["title"],
                "share_url": v["share_url"], "share_enabled": row["share_enabled"],
                "shopping_lines": len([i for i in v["shopping"] if not i["hidden"]]),
                "warnings": v["warnings"]}

    @mcp.tool()
    def share_event(id: str, enabled: bool | None = None, rotate: bool = False) -> dict:
        """Switch an event's share link on or off, or rotate it (the old link stops
        working at once; use when it reached the wrong people). Only when asked."""
        try:
            row = events.set_share(id, enabled=enabled, rotate=rotate)
        except events.NotFound:
            raise ValueError(f"No event has id {id!r}.") from None
        return {"id": row["id"], "share_enabled": row["share_enabled"], "share_url": events.share_url(row)}

    return mcp


def _find_event(id_or_title: str) -> dict:
    row = events.get(id_or_title)
    if row:
        return row
    q = id_or_title.casefold().strip()
    rows = events.list_live()
    exact = [r for r in rows if r["doc"]["title"].casefold() == q]
    hits = exact or [r for r in rows if q in r["doc"]["title"].casefold()]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise ValueError(f"No event matches {id_or_title!r}. Call list_events to see what exists.")
    titles = ", ".join(r["doc"]["title"] for r in hits[:10])
    raise ValueError(f"{len(hits)} events match {id_or_title!r}: {titles}. Ask which one, then use its id.")


def build_server(*, host: str, port: int, public_host: str | None, public_url: str | None, auth: bool) -> MCPServer:
    kwargs: dict = {"instructions": INSTRUCTIONS}
    if auth:
        public_host = public_host or f"{host}:{port}"
        from grocy_mcp.auth import verifier_from_env
        from mcp.server.auth.settings import AuthSettings

        issuer = os.environ["RECIPIE_MCP_OIDC_ISSUER"].rstrip("/")
        scopes = os.environ.get("RECIPIE_MCP_OIDC_SCOPES", "").split()
        kwargs["token_verifier"] = verifier_from_env("RECIPIE_MCP")
        kwargs["auth"] = AuthSettings(
            issuer_url=issuer,
            # Must equal the connector URL exactly as typed into Claude.
            resource_server_url=public_url or f"https://{public_host}/mcp",
            required_scopes=scopes or None,
        )
    mcp = MCPServer("recipie", **kwargs)
    return register(mcp)


def http_options(*, host: str, port: int, public_host: str | None, auth: bool) -> dict:
    """Transport settings for run(): mcp 2.x takes them there, not in the constructor."""
    opts: dict = {"host": host, "port": port, "streamable_http_path": "/mcp", "stateless_http": True}
    if public_host or auth:
        from mcp.server.transport_security import TransportSecuritySettings

        public_host = public_host or f"{host}:{port}"
        # Same trap as grocy-mcp: switching this on with an empty allow-list
        # rejects everything with 421.
        opts["transport_security"] = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[public_host, f"{host}:{port}", f"localhost:{port}"],
        )
    return opts


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="recipie mcp")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8771)
    p.add_argument("--public-host")
    p.add_argument("--public-url")
    p.add_argument("--no-auth", action="store_true", help="local testing only")
    a = p.parse_args(argv)
    db.init()
    pantry.watch_changes()  # drop the cached pantry on pantry.changed, as the web app does
    server = build_server(host=a.host, port=a.port, public_host=a.public_host, public_url=a.public_url,
                          auth=not a.no_auth)
    server.run(transport="streamable-http",
               **http_options(host=a.host, port=a.port, public_host=a.public_host, auth=not a.no_auth))
