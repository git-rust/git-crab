"""Reviewed load boundary for native RSpec discovery of the pinned CE QA files."""

import ledger
import rspec

# These modules define helpers and contexts. Their inclusion does not boot QA.
HELPERS = (
    "./qa/support/api.rb",
    "./qa/support/helpers/project.rb",
    "./qa/support/dates.rb",
    "./qa/support/helpers/mask_token.rb",
    "./qa/specs/features/shared_contexts/import/gitlab_group_migration_common.rb",
    "./qa/specs/features/shared_contexts/import/gitlab_project_migration_common.rb",
    "./qa/specs/features/shared_contexts/sends_and_resolves_test_alerts.rb",
    "./qa/specs/features/shared_contexts/variable_inheritance_shared_context.rb",
    "./qa/specs/features/shared_contexts/web_ide_shared_context.rb",
)
SOURCES = "b9078c6441540bbbccf337e5313cbcd58913a27ce089cc0550db4abc6ce61b38"
BLOCKERS = "f2e2b69c65c2e5cead6164a64996fce963f69a7499f5f6783700fe16bf2c383f"
DECLARATIONS = "896732a09b87984a4457b81d2957a13b5e0b4de2c14793c81cbf804b269cfa65"
METRICS = "./qa/specs/features/api/8_monitor/metrics_spec.rb[1:1:1:1]"

REASONS = {
    "praefect_manager": ("praefect_manager = Service::PraefectManager.new",),
    "parallel": ("require 'parallel'",),
    "github_context": ("include_context 'with github import'",),
    "qa_extensions": ("include Runtime::Fixtures", "include Support::Data::Image"),
    "rspec_parameterized": ("using RSpec::Parameterized::TableSyntax", "with_them do"),
    "fips_key_selection": ("if QA::Support::FIPS.enabled?",),
    "package_context": ("include_context 'packages registry qa scenario", "include_context 'npm docker container"),
}


def spec_files(tree, pinned):
    """Match the feature file set independently of how many IDs each file produced."""
    paths = {"./" + line.removeprefix("qa/") for line in tree.decode().splitlines() if line.endswith("_spec.rb")}
    expected = {key.split("[")[0] for key in pinned}
    ledger.require(paths == expected, "QA spec file drift")
    return sorted(paths)


def markers(data):
    lines = data.decode().splitlines()
    result = {}
    for kind, starts in REASONS.items():
        matches = [i for i, line in enumerate(lines, 1) if line.lstrip().startswith(starts)]
        if matches:
            result[kind] = matches
    return result


def partition(inputs, plan):
    """Use only the exact reviewed sources and dependency sites, including unloaded files."""
    digests = {key: ledger.digest(value) for key, value in inputs.items()}
    ledger.require(ledger.digest(ledger.encode(digests)) == SOURCES, "extended QA source drift")
    blocked = {name: sites for name, raw in inputs.items() if name not in HELPERS and (sites := markers(raw))}
    ledger.require(ledger.digest(ledger.encode(blocked)) == BLOCKERS, "extended QA dependency drift")
    selected, outside = {}, {}
    for key, row in plan.items():
        name = key.split("[")[0]
        if name in blocked:
            outside[key] = dict(family=rspec.source_family(key), ce_source="qa/" + name[2:],
                                ce_blob=row["ce_blob"], lines=blocked[name], required_legs=row["required_legs"])
        else:
            selected[key] = row
    return selected, outside


def skip_site(row):
    # This unconditional skip is in the body. Core --dry-run sees a ready declaration.
    if row["id"] == METRICS:
        return "qa/qa/specs/features/api/8_monitor/metrics_spec.rb#L20"
    return None
