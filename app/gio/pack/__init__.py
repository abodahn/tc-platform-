"""Garments IO / pack — finishing & shipping: size grid, carton plan, packing
station, labels, auto packing list -> shipping, ready-to-ship board, trace."""

TILES = [
    {"lane": "pack", "key": "station", "i18n": "gio.pack.tile.station", "en": "Packing station",
     "desc_i18n": "gio.pack.tile.station_d", "desc_en": "Scan a carton, scan pieces in, close it.",
     "icon": "qr", "endpoint": "gio.pack_station", "perm": "gio_pack", "group": "packing", "primary": True},
    {"lane": "pack", "key": "orders", "i18n": "gio.pack.tile.plan", "en": "Carton planning",
     "desc_i18n": "gio.pack.tile.plan_d", "desc_en": "Size grid per order, solid or ratio cartons, labels.",
     "icon": "boxes", "endpoint": "gio.pack_orders", "perm": "gio_pack", "group": "packing", "primary": False},
    {"lane": "pack", "key": "ready", "i18n": "gio.pack.tile.ready", "en": "Ready to ship",
     "desc_i18n": "gio.pack.tile.ready_d", "desc_en": "Orders by ship date: packed %, final audit, can ship.",
     "icon": "check", "endpoint": "gio.pack_ready", "perm": "gio_view", "group": "packing", "primary": False},
    {"lane": "pack", "key": "trace", "i18n": "gio.pack.tile.trace", "en": "Trace a garment",
     "desc_i18n": "gio.pack.tile.trace_d", "desc_en": "Carton, bundle or order: fabric to shipment.",
     "icon": "search", "endpoint": "gio.pack_trace", "perm": "gio_view", "group": "packing", "primary": False},
    {"lane": "pack", "key": "lists", "i18n": "gio.pack.tile.lists", "en": "Packing lists",
     "desc_i18n": "gio.pack.tile.lists_d", "desc_en": "Built from closed cartons; print, Excel, send to shipping.",
     "icon": "report", "endpoint": "gio.pack_lists", "perm": "gio_view", "group": "packing", "primary": False},
]


def search(conn, q, user):
    from app.gio.pack import services
    return services.search(conn, q, user)


def my_work(conn, user):
    from app.gio.pack import services
    return services.my_work(conn, user)


def sweep(conn):
    from app.gio.pack import services
    services.sweep(conn)
