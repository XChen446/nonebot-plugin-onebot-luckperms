"""Test-only guard for reserved-group rebuild in an exclusive disposable DB.

The invoking managed runtime must provision a fresh random probe group/node and
export their names plus OBLP_OFFICIAL_ISOLATED_DB=1 and
OBLP_OFFICIAL_EXCLUSIVE_RUNTIME=1. Neither this module nor the tests bootstrap
containers or delete the marker. No unknown user/group mutation is forwarded.
"""
import os
import re
from tests.official.harness import configuration, MissingOfficialEnvironment, UnsafeOfficialTarget


async def builtin_preflight(rest, *, users, groups, env=None):
    env = os.environ if env is None else env
    configuration('OBLP_INTEGRATION_ALLOW_BUILTIN_RESET', env=env)
    names = ('OBLP_OFFICIAL_ISOLATED_DB', 'OBLP_OFFICIAL_EXCLUSIVE_RUNTIME')
    if any(env.get(name) != '1' for name in names):
        raise MissingOfficialEnvironment('Builtin reset requires explicit isolated DB and exclusive runtime authorization')
    marker = env.get('OBLP_OFFICIAL_PROBE_GROUP', '')
    key = env.get('OBLP_OFFICIAL_PROBE_NODE', '')
    if not re.fullmatch(r'oblp[a-z0-9]{20,32}', marker) or not re.fullmatch(r'test\.official\.probe\.[a-f0-9]{32}', key):
        raise MissingOfficialEnvironment('Builtin reset requires managed random probe marker')
    if set(await rest.list_users()) - set(users):
        raise UnsafeOfficialTarget('Builtin reset refused unknown users; no mutation performed')
    if set(await rest.list_groups()) - (set(groups) | {'default', marker}):
        raise UnsafeOfficialTarget('Builtin reset refused unknown groups; no mutation performed')
    if await rest.list_tracks():
        raise UnsafeOfficialTarget('Builtin reset refused unknown tracks; no mutation performed')
    nodes = await rest.get_nodes('group', marker)
    if len(nodes) != 1 or nodes[0].key != key or not nodes[0].value or nodes[0].contexts.to_pairs() or nodes[0].expiry is not None:
        raise UnsafeOfficialTarget('Builtin reset probe marker mismatch; no mutation performed')
    if await rest.get_nodes('group', 'default'):
        raise UnsafeOfficialTarget('Builtin reset requires empty default group; no mutation performed')


class ExactBootstrapClient:
    """Real REST forwarding with per-operation ownership checks, not a fake LP."""
    def __init__(self, rest, users, groups, reserved):
        self.rest, self.users, self.groups, self.reserved = rest, users, groups, reserved

    def __getattr__(self, name):
        return getattr(self.rest, name)

    async def remove_nodes(self, kind, subject, nodes):
        self.check(kind, subject)
        return await self.rest.remove_nodes(kind, subject, nodes)

    async def add_nodes(self, kind, subject, nodes):
        self.check(kind, subject)
        return await self.rest.add_nodes(kind, subject, nodes)

    async def create_group(self, name):
        self.check('group', name)
        return await self.rest.create_group(name)

    async def delete_group(self, name):
        self.check('group', name)
        return await self.rest.delete_group(name)

    def check(self, kind, subject):
        allowed = self.users if kind == 'user' else self.groups | {self.reserved}
        if subject not in allowed:
            raise UnsafeOfficialTarget('Bootstrap refused unknown holder mutation')
