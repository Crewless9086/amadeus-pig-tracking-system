# Third-party notices

SONOFF AES-CBC wire compatibility and empty `getState` request shape were adapted
from AlexxIT/SonoffLAN v3.13.3, `custom_components/sonoff/core/ewelink/local.py`
and `base.py`. No SonoffLAN control loop, cloud login or integration is bundled.
The optional `sonoff.py` bridge calls the separately installed maintained
SonoffLAN v3.13.3 session and raw message dispatcher at exact commit
`3f329db36477fcc6ebc148db7b35e1187c20097d`. It does not bundle that integration
or copy its cloud login/client implementation. The bounded pre-send throttle
condition follows that pinned client so the final send guard remains adjacent
to outbound payload construction.
Sources: https://github.com/AlexxIT/SonoffLAN/tree/v3.13.3

MIT License

Copyright (c) 2020 AlexxIT

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:
The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.
THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

The observer imports Home Assistant's existing python-zeroconf package; it does
not bundle or modify that LGPL-2.1-or-later library. Raw-record API review targets
the exact pairs Core2026.8.3 / python-zeroconf0.150.0 and
Core2026.12.2 / python-zeroconf0.154.0. Other and mixed pairs are refused. Cryptography
uses Home Assistant's bundled `cryptography` package. This protocol uses legacy
MD5 key derivation and AES-CBC for device compatibility, not authenticated
cryptographic source or hostile-network replay protection.
