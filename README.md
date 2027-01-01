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

[examples](examples) has a longer example for each language, and [CHANGELOG.md](CHANGELOG.md) says what each version brought.

## Tests

The tests need Python, Git and a current Node.js. They don't use an API key or the Gaara service: a small server on your computer answers.

```sh
python3 -m unittest discover tests
```

```sh
node --test tests/*.test.mjs
```

## Questions and security

Questions and faults go into the issues. Send security problems to contact@raeth.ai and don't open an issue for them.

## License

MIT, see [LICENSE](LICENSE). Only `harbor.py` and the `_harbor*.py` files in `python/gaara_sh` are under the Apache License 2.0,
see [LICENSE-APACHE](LICENSE-APACHE).
