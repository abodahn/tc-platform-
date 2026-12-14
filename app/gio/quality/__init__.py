"""
Garments IO — Quality lane: inline / end-line piece tally on the garment silhouette,
defect heatmap, Pareto, line & operator quality board, supervisor alerts, CAPA,
rework / scrap cost. Rolls up into app.quality through its services.
"""

TILES = [
    {"lane": "quality", "key": "check", "i18n": "gio.quality.tile.check", "en": "Inspect",
     "desc_i18n": "gio.quality.tile.check_d", "desc_en": "Inline and end-line check, one piece at a time.",
     "icon": "check", "endpoint": "gio.quality_check", "perm": "gio_inspect", "group": "quality", "primary": True},
    {"lane": "quality", "key": "heatmap", "i18n": "gio.quality.tile.heatmap", "en": "Defect heatmap",
     "desc_i18n": "gio.quality.tile.heatmap_d", "desc_en": "Where on the garment the defects are.",
     "icon": "target", "endpoint": "gio.quality_heatmap", "perm": "gio_view", "group": "quality", "primary": False},
    {"lane": "quality", "key": "pareto", "i18n": "gio.quality.tile.pareto", "en": "Pareto",
     "desc_i18n": "gio.quality.tile.pareto_d", "desc_en": "The few defects, operations and operators behind most faults.",
     "icon": "chart", "endpoint": "gio.quality_pareto", "perm": "gio_view", "group": "quality", "primary": False},
    {"lane": "quality", "key": "board", "i18n": "gio.quality.tile.board", "en": "Line & operator quality",
     "desc_i18n": "gio.quality.tile.board_d", "desc_en": "DHU, right first time and quality score, worst first.",
     "icon": "pulse", "endpoint": "gio.quality_board", "perm": "gio_view", "group": "quality", "primary": False},
    {"lane": "quality", "key": "capa", "i18n": "gio.quality.tile.capa", "en": "CAPA",
     "desc_i18n": "gio.quality.tile.capa_d", "desc_en": "Root cause, corrective action and proof it worked.",
     "icon": "wrench", "endpoint": "gio.quality_capa", "perm": "gio_view", "group": "quality", "primary": False},
    {"lane": "quality", "key": "codes", "i18n": "gio.quality.tile.codes", "en": "Defect codes",
     "desc_i18n": "gio.quality.tile.codes_d", "desc_en": "The defect list inspectors pick from, in three languages.",
     "icon": "settings", "endpoint": "gio.quality_codes", "perm": "gio_manage", "group": "setup", "primary": False},
]


def search(conn, q, user):
    from . import services
    return services.search(conn, q, user)


def my_work(conn, user):
    from . import services
    return services.my_work(conn, user)


def sweep(conn):
    from . import services
    services.sweep(conn)
