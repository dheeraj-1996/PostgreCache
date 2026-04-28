from dataclasses import dataclass, field
import time

@dataclass
class SessionState:
    in_transaction: bool = False
    txn_has_write:  bool = False
    last_write_ts:  float = 0.0   # 0 = no write yet; monotonic() values are always >> 0.5
    replicated_tables: set = field(default_factory=set)
    client_addr: str = ""
