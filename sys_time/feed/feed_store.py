import discord
from typing import Dict, Any, List, Optional, Tuple
from discord.ext import commands
from discord import ui
from logger import log

from . import __setup as feed_setup
from .__feed import (
    Message,
    commit_history,
    deliver,
    load_history,
    load_json,
    save_json,
    DATA_FILE,
)

# -------------------------------------------------
# CONFIGURACIÓN
# -------------------------------------------------
SALE_FILE = "sys_save/http/sale.json"

NAMESPACE = "feed_game_store"
# Catálogo que el feed ya anunció, por SKU. El historial de hashes no alcanza:
# un hash nuevo puede ser un alta o un cambio, y un SKU que desaparece no deja texto.
INDEX_KEY = "feed_game_store_index"
TAG = "STORE"

# Los tres acentos que pide el feed (nuevo / modificado / eliminado).
ACCENT_NEW = 5373171          # #51FCF3
ACCENT_MODIFIED = 16739584    # #FF6D00
ACCENT_REMOVED = 16711680     # #FF0000

TITLE_NEW = "# The webstore listed a new item:"
TITLE_MODIFIED = "# The webstore modified this article:"
TITLE_REMOVED = "# The webstore removed an item:"

LABEL_DISPLAY = "DISPLAY STORE ITEM"
LABEL_OLD = "OLD VERSION STORED BY THE BOT"
LABEL_NEW = "NEW VERSION DETECTED"

# Tope de Discord para la suma de todos los TextDisplay de un mensaje.
_TEXT_BUDGET = 4000


# -------------------------------------------------
# Collapsible (component type 24)
#
# La API lo agregó el 2026-12-17. discord.py (>=2.6, sin Collapsible todavía)
# manda el JSON tal cual: Container.add_item solo exige un Item, y al recibir
# la respuesta ignora los tipos que no conoce. No hace falta un fork.
# -------------------------------------------------
class _CollapsibleType:
    value = 24

    def __int__(self) -> int:
        return 24


class Collapsible(ui.Item):
    """Un grupo plegable (type 24) con un solo ítem."""

    def __init__(self, label: str, component: ui.Item, *, expanded: bool = False):
        super().__init__()
        self.label = (label or "Item")[:100]
        self.expanded = bool(expanded)
        self._component = component

    def _is_v2(self) -> bool:
        return True

    @property
    def type(self):  # noqa: A003 — discord.py lee .type.value en ítems interactivos
        return _CollapsibleType()

    def _has_children(self) -> bool:
        return True

    def walk_children(self):
        yield self._component
        if self._component._has_children():
            yield from self._component.walk_children()

    @property
    def _total_count(self) -> int:
        return 1 + len(tuple(self.walk_children()))

    def to_component_dict(self) -> dict:
        item: Dict[str, Any] = {
            "label": self.label,
            "components": [self._component.to_component_dict()],
        }
        # expanded ausente = cerrado (la versión vieja arranca plegada).
        if self.expanded:
            item["expanded"] = True
        return {"type": 24, "items": [item]}


# -------------------------------------------------
# GENERADOR DEL MENSAJE
# -------------------------------------------------
def _clip(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    if limit < 2:
        return "…"[0:limit]
    return text[: limit - 1].rstrip() + "…"


def _fit(heading: str, parts: List[str]) -> List[str]:
    """Reparte el presupuesto de 4000 entre el título y los cuerpos."""
    budget = max(0, _TEXT_BUDGET - len(heading))
    raws = [p.strip() for p in parts]
    if not raws:
        return []
    if sum(len(raw) for raw in raws) <= budget:
        return raws
    share = max(1, budget // len(raws))
    clipped = [_clip(raw, share) for raw in raws]
    leftover = budget - sum(len(piece) for piece in clipped)
    order = sorted(range(len(raws)), key=lambda i: len(raws[i]) - len(clipped[i]), reverse=True)
    for i in order:
        if leftover <= 0 or len(clipped[i]) >= len(raws[i]):
            continue
        nxt = _clip(raws[i], len(clipped[i]) + leftover)
        leftover -= len(nxt) - len(clipped[i])
        clipped[i] = nxt
    return clipped


def _item_text(item: dict, sku: str) -> str:
    text = item.get("text_entry")
    if not isinstance(text, str) or not text.strip():
        name = item.get("name") if isinstance(item.get("name"), str) else str(sku)
        text = f"### {name}"
    return text.strip()


def _item_section(item: dict, sku: str, text: str) -> ui.Item:
    icon = item.get("icon")
    name = item.get("name") if isinstance(item.get("name"), str) and item.get("name") else str(sku)
    if isinstance(icon, str) and icon.startswith(("http://", "https://")):
        return ui.Section(
            ui.TextDisplay(text),
            accessory=ui.Thumbnail(icon, description=name[:256]),
        )
    return ui.TextDisplay(text)


class FeedStoreNoticeView(ui.LayoutView):
    """
    Un contenedor con el título y uno o dos collapsibles.

    Nuevo / eliminado: un solo bloque, abierto.
    Modificado: versión vieja arriba (cerrada) y la nueva abajo (abierta),
    separadas por un divisor large.
    """

    def __init__(self, accent: int, title: str, blocks: List[Tuple[str, dict, str, bool]], *, divider: bool):
        super().__init__(timeout=None)
        texts = _fit(title, [text for _, _, text, _ in blocks])
        container = ui.Container(accent_colour=accent)
        container.add_item(ui.TextDisplay(title))
        for index, ((label, item, _text, expanded), text) in enumerate(zip(blocks, texts)):
            if divider and index:
                container.add_item(ui.Separator(
                    visible=True,
                    spacing=discord.SeparatorSpacing.large,
                ))
            sku = str(item.get("sku") or item.get("name") or "item")
            container.add_item(Collapsible(
                label,
                _item_section(item, sku, text),
                expanded=expanded,
            ))
        self.add_item(container)


def _make_notice(
    uid: str,
    label: str,
    accent: int,
    title: str,
    blocks: List[Tuple[str, dict, str, bool]],
    *,
    divider: bool,
) -> Message:
    def make() -> dict:
        # view nueva por canal: discord.py no reutiliza el estado del layout
        return {"view": FeedStoreNoticeView(accent, title, blocks, divider=divider)}

    return Message(uid=uid, label=label, make=make)


# -------------------------------------------------
# DIFF DEL CATÁLOGO
# -------------------------------------------------
def _snapshot_entry(sku: str, item: dict) -> dict:
    name = item.get("name")
    icon = item.get("icon")
    text = item.get("text_entry")
    digest = item.get("hash")
    return {
        "sku": str(sku),
        "name": name if isinstance(name, str) and name else str(sku),
        "icon": icon if isinstance(icon, str) else None,
        "hash": digest if isinstance(digest, str) else "",
        "text_entry": text if isinstance(text, str) else "",
    }


def _catalog(item_data: dict) -> List[Tuple[str, dict]]:
    ordered: List[Tuple[str, dict]] = []
    for sku, item in item_data.items():
        if not isinstance(item, dict):
            continue
        digest = item.get("hash")
        if not isinstance(digest, str) or not digest:
            continue
        ordered.append((str(sku), item))
    return ordered


def _changed(previous: dict, item: dict) -> bool:
    digest = item.get("hash") if isinstance(item.get("hash"), str) else ""
    if (previous.get("hash") or "") != digest:
        return True
    icon = item.get("icon") if isinstance(item.get("icon"), str) else None
    return (previous.get("icon") or None) != icon


def load_store_index() -> Optional[Dict[str, dict]]:
    """None = todavía no hay foto (primer ciclo tras el parche). {} es una foto vacía."""
    data = load_json(DATA_FILE, {})
    raw = data.get(INDEX_KEY) if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        return None
    index: Dict[str, dict] = {}
    for sku, item in raw.items():
        if isinstance(sku, str) and isinstance(item, dict):
            entry = dict(item)
            entry.setdefault("sku", sku)
            index[sku] = entry
    return index


def save_store_index(index: Dict[str, dict]) -> None:
    # Se relee para no pisar los hashes de este feed ni los de los demás.
    data = load_json(DATA_FILE, {})
    if not isinstance(data, dict):
        data = {}
    data[INDEX_KEY] = index
    save_json(DATA_FILE, data)


def _notices(
    ordered: List[Tuple[str, dict]],
    index: Optional[Dict[str, dict]],
    already_sent: set,
) -> List[Message]:
    """
    Eliminados, después modificados, después nuevos.

    Así el alta queda al final del canal (lo último que se lee).
    Sin foto previa no hay forma de saber qué se borró ni cómo era el texto
    viejo: lo que no esté en el historial de hashes sale como alta, igual que antes.
    """
    messages: List[Message] = []
    current = {sku: item for sku, item in ordered}

    if index is not None:
        for sku, previous in index.items():
            if sku in current:
                continue
            label = str(previous.get("name") or sku)
            digest = previous.get("hash") or sku
            messages.append(_make_notice(
                uid=f"del:{sku}:{digest}",
                label=label,
                accent=ACCENT_REMOVED,
                title=TITLE_REMOVED,
                blocks=[(LABEL_DISPLAY, previous, _item_text(previous, sku), True)],
                divider=False,
            ))

        for sku, item in ordered:
            previous = index.get(sku)
            if previous is None or not _changed(previous, item):
                continue
            stored = _snapshot_entry(sku, item)
            label = str(stored.get("name") or sku)
            messages.append(_make_notice(
                uid=f"mod:{sku}:{stored['hash']}",
                label=label,
                accent=ACCENT_MODIFIED,
                title=TITLE_MODIFIED,
                blocks=[
                    (LABEL_OLD, previous, _item_text(previous, sku), False),
                    (LABEL_NEW, stored, _item_text(stored, sku), True),
                ],
                divider=True,
            ))

    for sku, item in ordered:
        if index is not None and sku in index:
            continue
        digest = item.get("hash")
        if index is None and digest in already_sent:
            continue
        stored = _snapshot_entry(sku, item)
        messages.append(_make_notice(
            uid=str(digest),
            label=str(stored.get("name") or sku),
            accent=ACCENT_NEW,
            title=TITLE_NEW,
            blocks=[(LABEL_DISPLAY, stored, _item_text(stored, sku), True)],
            divider=False,
        ))

    return messages


# -------------------------------------------------
# Lógica principal – tienda
# -------------------------------------------------
async def process_feed_game_store(bot: commands.Bot, progress=None, progress_key: str = None) -> int:
    sale: Dict[str, Any] = load_json(SALE_FILE, {})
    if not isinstance(sale, dict):
        sale = {}

    item_data = sale.get("item_data") or {}
    if not isinstance(item_data, dict):
        item_data = {}

    targets = feed_setup.targets(NAMESPACE)
    previous = load_history(NAMESPACE)
    already_sent = set(previous)
    index = load_store_index()

    #=================#
    # PROCESS OF DATA #
    #=================#
    ordered = _catalog(item_data)
    current = [item["hash"] for _, item in ordered]
    pack_data = sale.get("pack_data")
    failed = isinstance(sale.get("service-last_fail"), str) and bool(sale.get("service-last_fail").strip())
    # Un catálogo vacío solo es real si el último escaneo dejó secciones y no falló.
    # Si sale.json se lee a medias (el scanner lo reescribe entero) pack_data no está.
    trust_catalog = (not failed) and isinstance(pack_data, dict) and bool(pack_data)

    if not ordered and not (trust_catalog and index):
        if index or previous:
            log(
                f"[FEED - {TAG}]: EMPTY CATALOG IGNORED "
                f"(indexed={len(index or {})}, history={len(previous)}). NOT A WIPE.",
                "feed", level="WARN", show=False,
            )
        log(f"[FEED - {TAG}]: THREAD CLOSED.", "feed", show=False)
        log("", "feed", show=False)
        return 0

    messages = _notices(ordered, index, already_sent)
    removed = sum(1 for msg in messages if msg.uid.startswith("del:"))
    modified = sum(1 for msg in messages if msg.uid.startswith("mod:"))
    fresh = len(messages) - removed - modified
    log(
        f"[FEED - {TAG}]: [CHANNELS: {len(targets)}] "
        f"[NEW: {fresh}] [MODIFIED: {modified}] [REMOVED: {removed}] [CATALOG: {len(ordered)}]",
        "feed", show=False,
    )

    next_index = {sku: _snapshot_entry(sku, item) for sku, item in ordered}

    #==============#
    # CLOSE THREAD #
    #==============#
    # Nadie suscrito, o nada cambió: la foto queda en el catálogo de ahora,
    # para que un canal nuevo no reciba todo el pasado.
    if not targets or not messages:
        commit_history(NAMESPACE, previous, current, keep=len(ordered), replace=True)
        save_store_index(next_index)
        if index is None:
            log(f"[FEED - {TAG}]: INDEX SEEDED ({len(next_index)} ITEM(S)). REMOVALS START NEXT CYCLE.", "feed", show=False)
        log(f"[FEED - {TAG}]: THREAD CLOSED.", "feed", show=False)
        log("", "feed", show=False)
        return 0

    #==================#
    # MESSAGE DELIVERY #
    #==================#
    sent = await deliver(bot, TAG, targets, messages, progress=progress, progress_key=progress_key)

    # Igual que antes: al cerrar el ciclo la foto es el catálogo actual,
    # aunque algún envío haya fallado (no se reintenta cada 30 min).
    commit_history(NAMESPACE, previous, current, keep=len(ordered), replace=False)
    save_store_index(next_index)
    if index is None:
        log(f"[FEED - {TAG}]: INDEX SEEDED ({len(next_index)} ITEM(S)). REMOVALS START NEXT CYCLE.", "feed", show=False)

    log(f"[FEED - {TAG}]: [SENT: {sent}]", "feed", show=False)
    log(f"[FEED - {TAG}]: THREAD CLOSED.", "feed", show=False)
    log(" ", "feed", show=False)
    return sent
