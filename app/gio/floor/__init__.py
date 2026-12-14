"""Garments IO / floor lane: TV screens, the per-line rollup, machine response (MMS)."""

TILES = [
    {"lane": "floor", "key": "overview", "i18n": "gio.floor.tile.overview", "en": "Floor overview",
     "desc_i18n": "gio.floor.tile.overview_d", "desc_en": "Every line at a glance: output, efficiency, quality, machines.",
     "icon": "factory", "endpoint": "gio.floor_overview", "perm": "gio_view", "group": "floor", "primary": True},
    {"lane": "floor", "key": "tv", "i18n": "gio.floor.tile.tv", "en": "TV screens",
     "desc_i18n": "gio.floor.tile.tv_d", "desc_en": "Full-screen boards for the floor TVs, rotating by themselves.",
     "icon": "monitor", "endpoint": "gio.floor_tv", "perm": "gio_view", "group": "floor", "primary": False},
    {"lane": "floor", "key": "machines", "i18n": "gio.floor.tile.machines", "en": "Machine response",
     "desc_i18n": "gio.floor.tile.machines_d", "desc_en": "Response time, MTTR, MTBF per line, department and machine.",
     "icon": "wrench", "endpoint": "gio.floor_machines", "perm": "gio_view", "group": "machines", "primary": False},
    {"lane": "floor", "key": "downtime", "i18n": "gio.floor.tile.downtime", "en": "Downtime now",
     "desc_i18n": "gio.floor.tile.downtime_d", "desc_en": "Machines stopped right now and minutes lost per line today.",
     "icon": "alert", "endpoint": "gio.floor_downtime", "perm": "gio_view", "group": "machines", "primary": False},
]


def search(conn, q, user):
    from app.gio.floor import services
    return services.search(conn, q, user)


def my_work(conn, user):
    from app.gio.floor import services
    return services.my_work(conn, user)


def sweep(conn):
    from app.gio.floor import services
    services.sweep(conn)
