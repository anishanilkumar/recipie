import asyncio

import pytest
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import UnexpectedToolError

from recipie import db
from recipie.mcp_server import build_server

CURRY = {
    "title": "Chicken curry",
    "tags": ["kerala"],
    "ingredients": [
        {"name": "Chicken", "role": "main", "grocy_product_ids": [1]},
        {"name": "Coconut oil", "role": "minor", "grocy_product_ids": [2],
         "substitutes": [{"name": "Ghee", "grocy_product_ids": [3]}]},
    ],
}


def call(name, **args):
    server = build_server(host="127.0.0.1", port=8771, public_host=None, public_url=None, auth=False)
    # Through the tool manager, so arguments are validated against the tool's
    # schema exactly as for a real client, but the Python result comes back
    # unwrapped (the server's own call_tool wraps it).
    try:
        return asyncio.run(server._tool_manager.call_tool(name, args, Context(mcp_server=server)))
    except UnexpectedToolError as e:  # the tool's own exception, as the model reads it
        raise e.__cause__ from None


def test_save_then_check_cookable():
    saved = call("save_recipe", recipe=CURRY)
    assert saved["rev"] == 1
    # Coconut oil is out but ghee is in, so it is ready with a swap.
    assert saved["pantry_check"]["status"] == "ready"
    assert saved["pantry_check"]["swaps"] == [{"ingredient": "Coconut oil", "use": "Ghee"}]

    groups = call("whats_cookable")
    assert [r["title"] for r in groups["ready"]] == ["Chicken curry"]


def test_save_with_stale_rev_is_refused():
    saved = call("save_recipe", recipe=CURRY)
    db.save({**CURRY, "title": "Edited on phone"}, recipe_id=saved["id"])
    with pytest.raises(Exception, match="Someone edited it"):
        call("save_recipe", recipe=CURRY, id=saved["id"], expected_rev=1)


def test_get_by_title_and_delete_restore():
    saved = call("save_recipe", recipe=CURRY)
    assert call("get_recipe", id_or_title="chicken curry")["id"] == saved["id"]
    call("delete_recipe", id=saved["id"])
    assert call("list_recipes") == []
    call("restore_recipe", id=saved["id"])
    assert [r["title"] for r in call("list_recipes", tag="Kerala")] == ["Chicken curry"]


def test_find_pantry_products():
    hits = call("find_pantry_products", query="oil")
    assert hits[0]["name"] == "Coconut oil" and hits[0]["in_stock"] is False


def test_any_pack_size_in_stock_counts():
    # 2 (out) and 1 (in stock) both linked: the in-stock one is enough.
    saved = call("save_recipe", recipe={"title": "Fry", "ingredients": [
        {"name": "Chicken", "role": "main", "grocy_product_ids": [2, 1]}]})
    assert saved["pantry_check"]["status"] == "ready"


def test_steps_reference_ingredients_by_id():
    recipe = {"title": "Fry", "ingredients": [{"id": "chicken", "name": "Chicken", "role": "main", "amount": 500, "unit": "g"}],
              "steps": [{"text": "Fry the chicken", "ingredient_ids": ["chicken"]}]}
    saved = call("save_recipe", recipe=recipe)
    assert call("get_recipe", id_or_title=saved["id"])["recipe"]["steps"][0]["ingredient_ids"] == ["chicken"]

    bad = {**recipe, "steps": [{"text": "Fry", "ingredient_ids": ["beef"]}]}
    with pytest.raises(Exception, match="not in this recipe: beef"):
        call("save_recipe", recipe=bad)


def test_save_event_returns_a_share_link_and_scaled_list():
    rice = call("save_recipe", recipe={"title": "Rice", "servings": 4, "ingredients": [
        {"name": "Rice", "role": "main", "amount": 300, "unit": "g"}]})
    event = {"title": "Migrant Kitchen", "days": [{"label": "Day 1", "headcount": 40, "dishes": [
        {"name": "Rice", "recipe_id": rice["id"]}, {"name": "Inji curry", "status": "already_made"}]}]}
    saved = call("save_event", event=event)
    assert "/e/migrant-kitchen-" in saved["share_url"] and saved["shopping_lines"] == 1

    got = call("get_event", id_or_title="migrant")
    assert got["shopping"][0]["amount"] == 3000
    assert [e["title"] for e in call("list_events")] == ["Migrant Kitchen"]

    with pytest.raises(Exception, match="Someone edited it"):
        call("save_event", event=got["event"], id=saved["id"], expected_rev=0)
    with pytest.raises(Exception, match="aren't in the book"):
        call("save_event", event={"title": "X", "days": [{"label": "D", "dishes": [{"name": "Y", "recipe_id": "nope"}]}]})

    off = call("share_event", id=saved["id"], enabled=False)
    assert off["share_enabled"] is False


def test_share_recipe_makes_a_link_and_switches_it_off():
    saved = call("save_recipe", recipe=CURRY)
    on = call("share_recipe", id=saved["id"])
    assert on["share_enabled"] and "/s/chicken-curry-" in on["share_url"]
    assert call("share_recipe", id=saved["id"])["share_url"] == on["share_url"]
    off = call("share_recipe", id=saved["id"], enabled=False)
    assert off["share_enabled"] is False and off["share_url"] is None


def test_archived_recipes_leave_the_lists_until_asked():
    a = call("save_recipe", recipe={"title": "Everyday dal"})
    b = call("save_recipe", recipe={"title": "Old party rice"})
    out = call("archive_recipe", id=b["id"])
    assert out["archived"] is True
    assert [r["title"] for r in call("list_recipes")] == ["Everyday dal"]
    every = call("list_recipes", include_archived=True)
    assert {r["title"]: r.get("archived", False) for r in every} == {"Everyday dal": False, "Old party rice": True}
    groups = call("whats_cookable")
    assert all(r["id"] != b["id"] for g in ("ready", "almost", "no", "unknown") for r in groups[g])
    # A later edit that sends the whole recipe back keeps the flag.
    assert call("get_recipe", id_or_title=b["id"])["recipe"]["archived"] is True
    call("archive_recipe", id=b["id"], archived=False)
    assert len(call("list_recipes")) == 2 and a["id"]


def test_share_book_makes_a_link_per_friend():
    call("save_recipe", recipe=CURRY)
    a = call("share_book", friend="Rahul")
    assert a["enabled"] and "/b/rahul-" in a["url"]
    b = call("share_book", friend="Priya")
    assert a["url"] != b["url"]
    assert [x["name"] for x in call("list_book_links")] == ["Rahul", "Priya"]
    off = call("share_book", id=a["id"], enabled=False)
    assert off["enabled"] is False
    assert call("share_book", id=b["id"], remove=True) == {"id": b["id"], "removed": True}
    assert [x["name"] for x in call("list_book_links")] == ["Rahul"]
    with pytest.raises(Exception):
        call("share_book")
