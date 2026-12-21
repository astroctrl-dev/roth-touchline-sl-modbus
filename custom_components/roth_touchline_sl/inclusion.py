"""Framework-independent inclusion of attributable mapped inputs.

This model has no removal operation and does not infer any device mapping.
"""
from __future__ import annotations
from dataclasses import dataclass, field
import json
from typing import Any

# Owner policy for successful measured room/floor u16 words, not vendor codes.
OWNER_MEASURED_DISPLAY_MAX = 999
OWNER_MEASURED_PRESENCE_MAX = 9999
OWNER_MEASURED_PRESENCE_ONLY = "presence_without_current_temperature"
OWNER_MEASURED_NO_PRESENCE = "word_does_not_establish_presence"


def classify_owner_measured_word(raw: object, *, confirmed_profile: bool = False) -> str:
    """Apply product display bands, not Roth fault-code meanings."""
    if type(raw) is not int or not 0 <= raw <= 65535:
        return "invalid"
    if confirmed_profile:
        return "valid" if raw <= 1999 else "invalid" if raw <= 3000 else "fault"
    if raw <= OWNER_MEASURED_DISPLAY_MAX:
        return "valid"
    if raw <= OWNER_MEASURED_PRESENCE_MAX:
        return OWNER_MEASURED_PRESENCE_ONLY
    return OWNER_MEASURED_NO_PRESENCE

@dataclass(frozen=True, order=True)
class CandidateAddress:
    namespace: str
    address: str
    def __post_init__(self):
        if not self.namespace or not self.address: raise ValueError("candidate address required")

@dataclass(frozen=True, order=True)
class Attribution:
    identity: str
    parent: str
    channel: str
    candidate: CandidateAddress
    evidence_id: str
    synthetic: bool = True
    module_identity: str = ""
    parent_present: bool = False
    channel_typed: bool = False
    def __post_init__(self):
        if not all((self.identity,self.parent,self.channel,self.evidence_id,self.module_identity)):
            raise ValueError("identity, module, parent, channel, and evidence required")
        if self.parent_present is not True or self.channel_typed is not True:
            raise ValueError("explicit parent and typed-channel evidence required")
        if not (self.synthetic is True or (self.synthetic is False and self.candidate.namespace == "owner-rtu-holding")):
            raise ValueError("unrecognized attribution source")
    @property
    def owner_rtu(self) -> bool:
        return self.synthetic is False and self.candidate.namespace == "owner-rtu-holding"

    @property
    def key(self): return self.identity
    @property
    def scope(self): return self.parent,self.channel
    @property
    def canonical(self): return self.identity,self.module_identity,self.parent,self.channel,self.candidate

@dataclass(frozen=True)
class Observation:
    attribution: Attribution | None = None
    value: int | float | None = None
    quality: str = "missing"
    parent_present: bool | None = None
    freshness: int | None = None
    confirmed_profile: bool = False

@dataclass
class IdentityState:
    attribution: Attribution
    available: bool = False
    value: int | float | None = None
    raw_value: int | None = None
    quality: str = "unavailable"
    last_evidence_id: str = ""
    ambiguous: bool = False
    freshness_floor: int = -1
    last_freshness: int = -1
    presence_freshness: int = -1

@dataclass
class PendingAdd:
    attribution: Attribution
    token: int

@dataclass
class InclusionModel:
    inventory: dict[str,IdentityState] = field(default_factory=dict)
    pending: dict[str,PendingAdd] = field(default_factory=dict)
    loaded: set[str] = field(default_factory=set)
    conflicts: list[dict[str,str]] = field(default_factory=list)
    _next_token: int = 1
    _scope_owner: dict[tuple[str,str],str] = field(default_factory=dict)
    loss_watermarks: dict[tuple[str,str],int] = field(default_factory=dict)

    def observe(self, observation: Observation, *, reserve: bool = True) -> tuple[Attribution,...]:
        attr=observation.attribution
        if attr is None: return ()
        key=attr.key
        if observation.freshness is None:
            return ()
        state=self.inventory.get(key)
        measured=attr.identity.endswith(("_room_measured", "_floor_measured"))
        if measured and state is None:
            if observation.quality != "valid" or observation.parent_present is not True:
                return ()
            if attr.owner_rtu:
                if classify_owner_measured_word(observation.value, confirmed_profile=observation.confirmed_profile) not in (
                        "valid", OWNER_MEASURED_PRESENCE_ONLY):
                    return ()
            elif not (type(observation.value) is int and 0 <= observation.value <= 1999):
                return ()
        watermark=max(self.loss_watermarks.get((attr.parent,attr.channel),-1),
                      self.loss_watermarks.get((attr.parent,"*"),-1))
        if state is None and observation.freshness <= watermark:
            return ()
        if state is not None and observation.freshness <= max(watermark,state.freshness_floor,state.last_freshness):
            return ()
        if state is not None and state.attribution.canonical != attr.canonical:
            self._record_conflict(key,key,attr.evidence_id); self._ambiguous(key); return ()
        owner=self._scope_owner.get(attr.scope)
        if owner is not None and owner != key:
            incumbent=self.inventory[owner]
            if observation.freshness <= max(incumbent.last_freshness, incumbent.freshness_floor,
                                            incumbent.presence_freshness):
                return ()
            self._record_conflict(owner,key,attr.evidence_id); self._ambiguous(owner); return ()
        if state is None:
            self._scope_owner[attr.scope]=key
            state=self.inventory[key]=IdentityState(attr)
        if state.ambiguous: return ()
        state.last_evidence_id=attr.evidence_id
        self._update_measurement(state,observation)
        if not reserve or key in self.loaded or key in self.pending: return ()
        token=self._next_token; self._next_token+=1
        self.pending[key]=PendingAdd(attr,token)
        return (attr,)

    def observe_unattributed(self, observation: Observation, *, parent: str, channel: str | None = None) -> None:
        """Only exact parent loss/quality may affect that parent's known identities."""
        if observation.attribution is not None: raise ValueError("attribution supplied")
        if not parent: raise ValueError("exact parent scope required")
        if observation.freshness is None or observation.freshness < 0:
            raise ValueError("sequenced scoped observation required")
        # A valid measurement without attributable identity is neither identity nor loss.
        if observation.quality == "valid": return
        if channel == "*": raise ValueError("reserved channel value")
        if observation.quality not in ("unavailable", "timeout") or observation.parent_present is not False:
            return
        scope=(parent,channel if channel is not None else "*")
        if observation.freshness <= self.loss_watermarks.get(scope,-1): return
        self.loss_watermarks[scope]=observation.freshness
        for state in self.inventory.values():
            if state.attribution.parent != parent or (channel is not None and state.attribution.channel != channel): continue
            if observation.freshness <= max(state.last_freshness,state.freshness_floor): continue
            self._mark_unavailable(state,observation)

    def acknowledge(self, identity: str, token: int, *, success: bool) -> bool:
        """Registration acknowledgment changes adapter status only, never freshness."""
        attempt=self.pending.get(identity)
        if attempt is None or attempt.token != token: return False
        self.pending.pop(identity)
        if success: self.loaded.add(identity)
        return True

    def pending_token(self, identity: str) -> int | None:
        attempt=self.pending.get(identity); return attempt.token if attempt else None

    def has_owner_proof(self, identity: str) -> bool:
        state = self.inventory.get(identity)
        return bool(state and state.attribution.owner_rtu and not state.ambiguous
                    and max(state.presence_freshness, state.last_freshness) >= 0)

    def reserve_restored(self, identity: str) -> int | None:
        """Reserve a previously established identity for unavailable reattachment."""
        if identity not in self.inventory or identity in self.pending or identity in self.loaded:
            return None
        token=self._next_token; self._next_token+=1
        self.pending[identity]=PendingAdd(self.inventory[identity].attribution,token)
        return token

    def next_freshness(self) -> int:
        """Return a sequence above all persisted observations and loss fences."""
        values=[0]
        values.extend(state.last_freshness for state in self.inventory.values())
        values.extend(state.freshness_floor for state in self.inventory.values())
        values.extend(state.presence_freshness for state in self.inventory.values())
        values.extend(self.loss_watermarks.values())
        return max(values)+1

    def mark_parent_lost(self,parent: str,*,freshness: int,channel: str | None = None) -> None:
        if not parent or freshness < 0: raise ValueError("exact parent scope and non-negative freshness watermark required")
        if channel == "*": raise ValueError("reserved channel value")
        scope=(parent,channel if channel is not None else "*")
        if freshness <= self.loss_watermarks.get(scope,-1): return
        self.loss_watermarks[scope]=freshness
        for state in self.inventory.values():
            if state.attribution.parent == parent and (channel is None or state.attribution.channel == channel):
                if freshness <= max(state.last_freshness,state.freshness_floor): continue
                self._mark_unavailable(state,Observation(quality="unavailable",parent_present=False,freshness=freshness))

    def reconcile(self,identity: str,attribution: Attribution) -> bool:
        state=self.inventory.get(identity)
        if state is None or not state.ambiguous or state.attribution.canonical != attribution.canonical: return False
        state.ambiguous=False; state.available=False; state.value=None; state.quality="unavailable"
        self.conflicts=[c for c in self.conflicts if c.get("identity") != identity]
        return True

    def snapshot(self) -> dict[str,Any]:
        rows=[]
        for key,s in sorted(self.inventory.items()):
            a=s.attribution
            rows.append({"identity":key,"parent":a.parent,"channel":a.channel,"candidate_namespace":a.candidate.namespace,
              "candidate_address":a.candidate.address,"module_identity":a.module_identity,"evidence_id":a.evidence_id,
              "synthetic":a.synthetic,"parent_present":a.parent_present,"channel_typed":a.channel_typed,
              "last_evidence_id":s.last_evidence_id,"ambiguous":s.ambiguous,
              "freshness_floor":s.freshness_floor,"last_freshness":s.last_freshness,
              "presence_freshness":s.presence_freshness})
        losses=[{"parent":parent,"channel":channel,"freshness":value}
                for (parent,channel),value in sorted(self.loss_watermarks.items())]
        return {"version":4,"inventory":rows,"conflicts":[dict(c) for c in self.conflicts],
                "next_token":self._next_token,"loss_watermarks":losses}

    @classmethod
    def restore(cls,data: dict[str,Any]) -> "InclusionModel":
        if data.get("version") != 4 or not isinstance(data.get("inventory"),list): raise ValueError("unsupported snapshot")
        model=cls()
        for r in data["inventory"]:
            a=Attribution(r["identity"],r["parent"],r["channel"],CandidateAddress(r["candidate_namespace"],r["candidate_address"]),
              r["evidence_id"],r["synthetic"],r["module_identity"],r["parent_present"],r["channel_typed"])
            if a.key in model.inventory: raise ValueError("duplicate identity")
            presence = r.get("presence_freshness", r["last_freshness"])
            if type(presence) is not int or presence < -1:
                raise ValueError("invalid presence freshness")
            model.inventory[a.key]=IdentityState(a,available=False,value=None,raw_value=None,quality="unavailable",
              last_evidence_id=r["last_evidence_id"],ambiguous=r["ambiguous"],
              freshness_floor=max(r["freshness_floor"],r["last_freshness"],presence),
              last_freshness=r["last_freshness"],presence_freshness=presence)
        # Derive the complete scope index from authoritative inventory; serialized
        # indexes are not trusted or required and cannot omit a reserved identity.
        for key,s in model.inventory.items():
            scope=s.attribution.scope
            if scope in model._scope_owner: raise ValueError("conflicting identities in inventory scope")
            model._scope_owner[scope]=key
        model.conflicts=[dict(c) for c in data.get("conflicts",[])]
        for row in data.get("loss_watermarks",[]):
            scope=(row["parent"],row["channel"])
            model.loss_watermarks[scope]=max(int(row["freshness"]),model.loss_watermarks.get(scope,-1))
        model._next_token=max(1,int(data.get("next_token",1)))
        return model

    def dumps(self) -> str: return json.dumps(self.snapshot(),sort_keys=True,separators=(",",":"))
    @classmethod
    def loads(cls,payload: str) -> "InclusionModel": return cls.restore(json.loads(payload))

    def _update_measurement(self,state: IdentityState,obs: Observation) -> None:
        if state.ambiguous: return
        a=obs.attribution
        if a is None or obs.parent_present is not True or obs.freshness is None:
            self._mark_unavailable(state,obs); return
        if obs.freshness <= max(state.freshness_floor,state.last_freshness):
            return
        state.last_evidence_id=a.evidence_id
        identity=state.attribution.identity
        measured=identity.endswith(("_room_measured", "_floor_measured"))
        raw=obs.value
        state.raw_value=int(raw) if isinstance(raw,int) and not isinstance(raw,bool) and 0 <= raw <= 65535 else None
        if obs.quality != "valid" or raw is None:
            state.freshness_floor=max(state.freshness_floor,obs.freshness)
            state.available=False; state.value=None; state.quality=obs.quality; return
        if measured:
            if not isinstance(raw,int) or isinstance(raw,bool) or not 0 <= raw <= 65535:
                state.freshness_floor=max(state.freshness_floor,obs.freshness)
                state.available=False; state.value=None; state.quality="invalid"; return
            if a.owner_rtu:
                band = classify_owner_measured_word(raw, confirmed_profile=obs.confirmed_profile)
                if band in ("valid", OWNER_MEASURED_PRESENCE_ONLY):
                    state.presence_freshness = obs.freshness
                if band != "valid":
                    state.freshness_floor = max(state.freshness_floor, obs.freshness)
                    state.available = False
                    state.value = None
                    state.quality = band
                    return
            elif raw >= 2000:
                state.freshness_floor=max(state.freshness_floor,obs.freshness)
                state.available=False; state.value=None; state.quality="fault" if raw > 3000 else "invalid"; return
            decoded=raw / 10.0
        elif identity.endswith("_room_target"):
            if not isinstance(raw,(int,float)) or isinstance(raw,bool):
                state.freshness_floor=max(state.freshness_floor,obs.freshness)
                state.available=False; state.value=None; state.quality="invalid"; return
            decoded=float(raw) / 10.0
        else:
            decoded=raw
        state.last_freshness=obs.freshness; state.available=True; state.value=decoded; state.quality="valid"

    def _mark_unavailable(self,state: IdentityState,obs: Observation) -> None:
        if obs.freshness is not None: state.freshness_floor=max(state.freshness_floor,obs.freshness)
        state.available=False; state.value=None; state.raw_value=None
        if state.ambiguous: state.quality="ambiguous"
        else: state.quality="unavailable" if obs.quality == "valid" else obs.quality

    def _ambiguous(self,key: str) -> None:
        s=self.inventory[key]; s.ambiguous=True; s.freshness_floor=max(s.freshness_floor,s.last_freshness)
        s.available=False; s.value=None; s.quality="ambiguous"

    def _record_conflict(self,identity: str,incoming: str,evidence: str) -> None:
        row={"identity":identity,"incoming_identity":incoming,"incoming_evidence":evidence}
        if row not in self.conflicts: self.conflicts.append(row)
