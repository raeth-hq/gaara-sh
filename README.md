# gaara-sh

Python and TypeScript packages to create [Gaara](https://gaara.sh) sandboxes, run commands in them and manage their files.

## Install

```sh
pip install gaara-sh
```

```sh
npm install gaara-sh
```

Create an API key in the [Gaara dashboard](https://app.gaara.sh) and set `GAARA_API_KEY` in your environment.
Keep the key out of your code. A running sandbox costs credit.

## Python

```python
from gaara_sh import Gaara

box = Gaara().create()
try:
    print(box.run("echo hello")["stdout"], end="")
finally:
    box.delete()
```

More in [python/README.md](python/README.md).

## TypeScript

```ts
import { Gaara } from "gaara-sh";

const box = await new Gaara().create();
try {
  process.stdout.write((await box.run("echo hello")).stdout);
} finally {
  await box.delete();
}
```

More in [typescript/README.md](typescript/README.md).

Everything else is in the documentation at [docs.gaara.sh](https://docs.gaara.sh).

## Questions and security

Questions and faults go into the issues. Send security problems to contact@raeth.ai and don't open an issue for them.

## License

MIT, see [LICENSE](LICENSE). Only `harbor.py` and `_harbor_guest.py` in `python/gaara_sh` are under the Apache License 2.0,
see [LICENSE-APACHE](LICENSE-APACHE).
