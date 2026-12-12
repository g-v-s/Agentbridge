"""Identify unchanged files from the pre-receipt version distributed with AgentBridge."""

from bridge import digest, raw


OLD_SKILL = {
    "SKILL.md": "636039e82e3ae5a525fd5e5eeb09d95c3c07d880f9a2952c73007e1e3b00433e",
    "assets/AGENTS.md": "96a1f78ffbd1ffeea9ba6b9fae8f7670397fdde3e20d172338e13b5c1f4afce8",
    "assets/CLAUDE.md": "fcbba7dfd417e2a88a87a7b88585b3778ab06796636a67c8d56a2178ecaf0acd",
    "assets/HANDOFF.md": "2ce0bb9476b381e17fc4e09586c9b5d8bda00f8f015ed77c22e6949d1e48efe9",
    "scripts/global_hook.py": "0a0a4875caf4a598a8e85ea7f6d05c4f9bf55ee3c21914c8b8be9b526e2f49c2",
    "scripts/install.py": "a1f9b2714a7be3bef9e97ef9edf8909ccf399f657d4538818ad3c569f7957863",
    "scripts/record.py": "8b91a997bbe3cce7951bd0266f1c9648135152354e221689137b0d7c7400b91d",
    "scripts/setup.py": "037a897b436a0bd73b1581183a6f068b06d1c1f66f74e4becd42152d9cf15ccf",
}
OLD_APP = {
    "AgentBridge.exe": "5580e40ffae5a94a70c3a987da872ec5758c02074b4d547619d042c36521bf37",
    "AgentBridge.cmd": "f892e0db5514232cc61e173113f195b66883160045e24e073e61e4f742dad6d0",
    "LICENSE": "337d154df2102a463d0902fe3a78a3f63f4da82655b250c34b5ca53812f0a674",
    "README.md": "2b2ee894854046f7d8ebb381665bc06711b73cb24611ad4935cb41b050fc3f94",
    "app/agentbridge.pyw": "4f5effb1779d8a1a64d790b04c0b503fcb9b10327023e6ceac7cd7a34747f7d3",
    "app/agentbridge.ico": "54126a711b99695d03715cdb63193565db3d2feb9361b8b180cf8459c736fbdc",
    "app/logo.png": "8840c7a6e6adb64fd2de56c9a8142a2083e1733aa3fe8278db555af7faf423dc",
    "app/logo-64.png": "b4dfec13fdaf30da55f5886ad9e2a93b9f1d0ac052983c9c2600d42b540a35af",
    **{"agentbridge/" + name: fingerprint for name, fingerprint in OLD_SKILL.items()},
}
OLD_APP_MARKER = b"Installed by AgentBridge. Removing everything in AgentBridge deletes this folder.\n"

# Recognize standalone scripts shipped immediately before the current receipt fixes.
OLD_STANDALONE = {
    "bridge.py": ("8088cb3a3fdde4751d72439aa5caf0fa08689bbf1d86338fa2194cec64e74392",
                  "914b606b4787abdc4e733da62e651f3537f1d36aeb64039b4a09dd9cebfab74d"),
    "global_hook.py": ("902866f4b00f290f88b1731366e46697d5bdd23466740b29d34ecd7747d376fe",
                       "157e5711de13926db36906c968345d0c6c1c678506e0db61c592d99e8940916d"),
    "hook_config.py": ("9ccef51504437245003a3b75e251bf84cfbba358c71b85a022bfd3b77bc884ca",
                       "65ab24dab55a12e863652e8361799a7f6a5b76cbd69ddddf969e85a1e8384990"),
    "legacy.py": ("e01671169508bff70bc5676df9a68dd1ac46045121c5c952cf1e83e142a4511a",
                  "5d95469c1770ca6160ef1884c09cc5282cbf25598eeea5212335a333fd4847c0"),
    "receipt.py": ("fed0eac333b2019b7d286074ce74a3736da398b2c70143dfc7f52aacb4eb1bb0",
                   "022e0b8615e1977e9d66adeebb98dc78774d20a6173d923cdf1e43fec513a16d"),
    "record.py": ("2355d5bf7369218b9e8bbec1f937fbdab2f8c560c8091f662340cd4019d89a15",
                  "9ff6a3e792b40eaae1867b529f46c864af23eebdc9e27d08403e940db32832ef"),
    "setup.py": ("884cff5f6a7829575ac3fe352e982212fb3735947756480929626f501194c565",
                 "f664fc4b22dbb600c8b14744bbc70bf0819d29385328975e25f869a36b8cdbfd"),
}


def matches(data, relative, payload=OLD_SKILL):
    if data is None:
        return False
    fingerprints = payload[relative]
    if isinstance(fingerprints, str):
        fingerprints = (fingerprints,)
    return any(checksum in fingerprints for checksum in (digest(data), digest(data.replace(b"\r\n", b"\n"))))


def replace_payload(plan, target, relative, contents, payload=OLD_SKILL):
    current = raw(target)
    if plan.entry(target) is None and relative in payload and matches(current, relative, payload):
        plan.add(target, contents, edit_existing=True, original=None, expected=current)
    else:
        plan.add(target, contents, expected=current)
