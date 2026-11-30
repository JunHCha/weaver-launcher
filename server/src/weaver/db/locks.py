"""Advisory lock keys, all in one namespace (two-integer form).

Advisory locks are per database, so independent Weaver databases on one
server never contend.
"""

NAMESPACE = 0x57454156  # "WEAV"
MIGRATIONS = 1
SCHEDULER = 2
# Lane locks use (LANE_NAMESPACE, hashtext(lane)).
LANE_NAMESPACE = NAMESPACE + 1
# Stage-run locks use (STAGE_NAMESPACE, hashtext(source_id)).
STAGE_NAMESPACE = NAMESPACE + 2
# Store write locks use (STORE_NAMESPACE, hashtext(store name)); see weaver.db.store.
STORE_NAMESPACE = NAMESPACE + 3
