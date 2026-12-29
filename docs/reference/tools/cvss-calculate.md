# `cvss_calculate`

The base score and severity of a CVSS v3.1 or v4.0 vector, computed offline.

Use it for every score derived from a vector. A CVSS score is a fixed calculation, so
there is no reason to estimate one, search for it or read it off a website. The tool
does the arithmetic only: choosing metric values that describe the finding honestly is
still up to the model and to you. For the published score of a known CVE, use
[`cve_lookup`](cve-lookup.md).

The tool belongs to the `scoring` group, so the main assistant
[loads it](load-tools.md) when it first needs a score. Built-in
[agent profiles](../agent-profiles.md) do not include it.

## Parameters

| Parameter | Type | Default | Description |
|---|---|---|---|
| `vector` | string | **required** | The vector, up to 400 characters, normally starting with `CVSS:3.1/` or `CVSS:4.0/`. |
| `version` | string | — | `3.1` or `4.0`. Only for a vector without its `CVSS:` prefix. |

A vector is rejected, with the reason, when:

- its version is not 3.1 or 4.0, or `version` contradicts its prefix
- a metric or value is unknown, repeated or not in `METRIC:VALUE` form; both are
  case-sensitive
- a base metric is missing
- v4.0 metrics are out of order. The v4.0 specification fixes the order, and the error
  gives the vector in the right one. v3.1 accepts any order.

## Scores

| Version | Reported |
|---|---|
| 3.1 | The base score. Temporal and environmental metrics are accepted and listed as not scored. |
| 4.0 | The base score (`CVSS-B`). When the vector sets threat or environmental metrics, also the score with those applied, named `CVSS-BT`, `CVSS-BE` or `CVSS-BTE`. Supplemental metrics never change a score. |

v4.0 scores come from the MacroVector table and interpolation of
[FIRST's reference calculator](https://github.com/FIRSTdotorg/cvss-v4-calculator).
A result exactly halfway between two scores rounds up.

!!! note "A 0.1 difference from other v4.0 calculators"
    Calculators without the
    [November 2024 rounding fix](https://github.com/RedHatProductSecurity/cvss-v4-calculator/pull/67)
    score 522 of the 104,976 possible base vectors 0.1 too low, because of
    floating-point error. FIRST's published test scores have the same error.

## Approval

Auto-approved by the packaged rules, because it only does arithmetic on its arguments:

```yaml
- allow: "cvss_calculate({})"
```

In `strict` mode it prompts, and approval widens to **the whole tool**.

## Returns

The score, its severity (`None`, `Low`, `Medium`, `High` or `Critical`) and the complete
vector in standard order.

Metadata carries `version`, `base_score` and `base_severity`. For v4.0 it adds
`nomenclature`, `score` and `severity`, which describe the score with every metric in the
vector applied.

## Examples

```json
{ "vector": "CVSS:4.0/AV:N/AC:L/AT:P/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N" }
```

```text
CVSS v4.0 base score (CVSS-B): 9.2 Critical
Vector: CVSS:4.0/AV:N/AC:L/AT:P/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N
```

With no known exploit code (`E:U`), the same finding scores lower:

```text
CVSS v4.0 base score (CVSS-B): 9.2 Critical
With the vector's other metrics (CVSS-BT): 7.2 High
Vector: CVSS:4.0/AV:N/AC:L/AT:P/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N/E:U
```

## Related

- [`cve_lookup`](cve-lookup.md) — a CVE's published score, KEV status and EPSS.
- [`ledger`](ledger.md) — record the finding with its severity.
