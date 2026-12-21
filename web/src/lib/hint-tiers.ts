/**
 * Which long hints are two-tier, and what their short lead is (#2413 F15).
 *
 * One registry so a hint cannot be two-tier on one surface and a wall of text
 * on another — the same reason the field table exists. Several of these render
 * on four surfaces.
 *
 * ## The invariant, and why it is derived rather than listed
 *
 * `hint-tiers.test.ts` reads `messages/en.json` and requires **every** hint
 * string at or over `LONG` characters to appear here. So a new long hint fails
 * the build until it is split, rather than shipping as the thing F15 is about
 * and being found by a reader.
 *
 * The threshold is the finding's own: it counted the strings at 250 and up. It
 * is a floor on when a split is REQUIRED, not a style rule — a shorter hint may
 * be split if the split helps.
 *
 * ## What goes in the lead
 *
 * What the control does, and — for anything that relaxes a protection — the
 * consequence of relaxing it. Mechanism, precedence and alternatives go behind
 * the icon. So an operator never has to open anything to learn that a setting
 * lets third-party code run on a runner; they open it to learn how.
 */

/** The length at or above which a hint must carry a lead. */
export const LONG = 250

/**
 * The length at or above which a native `title=` is an EXPLANATION rather than
 * a label, and so must not be delivered as a hover at all.
 *
 * Lower than `LONG` on purpose, and the asymmetry is the point. A long hint
 * rendered on screen is readable by everyone and merely wants a disclosure, so
 * 250 is a fair bar for "deserves a lead". A hover is strictly worse than that
 * for the same words: it is unreachable on touch and invisible to a keyboard,
 * so the length at which it stops being acceptable is lower.
 *
 * Measured when the eight were migrated (#2432): every native `title=` that
 * resolves to a catalogue key is now under this, the longest being a short
 * label on an icon button. So this ratchets from a clean baseline, with no
 * ledger and nothing exempted — and unlike `LONG` it catches the next
 * 150-character hover, which was the whole reason to migrate rather than
 * leave the gate forbidding only what nobody had written.
 */
export const TITLE_EXPLANATION = 120

/**
 * Long hint key → its short lead key, both relative to the same namespace.
 *
 * Keyed by the hint rather than by the field, because a hint is what has a
 * length and some fields carry more than one.
 */
export const HINT_LEADS: Record<string, string> = {
  // exclude (#2548). Shared by bulk update and the assignment-rule editor,
  // which is exactly the case this registry exists for: one hint, two
  // surfaces, and it must be two-tier on both.
  selectorHint: 'selectorLead',
  // workspaceDetail
  'fields.oidcAudiencesHint': 'fields.oidcAudiencesLead',
  'allowForkPrPlans.hint': 'allowForkPrPlans.lead',
  'fields.driftIgnoreRulesHint': 'fields.driftIgnoreRulesLead',
  'fields.dynamicInventoryEnabledHint': 'fields.dynamicInventoryEnabledLead',
  'fields.inventoryScriptsEnabledHint': 'fields.inventoryScriptsEnabledLead',
  // Three-state since #2592, and the lead carries the half an operator must
  // not have to open anything for: that not verifying accepts any key a host
  // presents, and that trusting on first contact still refuses a changed one.
  // The mechanism -- the rendered file being an allow-list, and the setting
  // being process-wide, which together are why the middle state exists at all
  // -- goes behind the icon.
  'fields.sshHostKeyPolicyHint': 'fields.sshHostKeyPolicyLead',
  'fields.bindPlanHelp': 'fields.bindPlanLead',
  // adminOidcGrants (#2782). The conditions ARE the control, so the lead carries the
  // consequence -- every condition must hold, and an absent claim refuses -- while the
  // advice on WHICH claims to name goes behind the icon.
  'form.conditionsHint': 'form.conditionsLead',
  // The grant's own ceiling. The lead carries the unit and what blank means; the
  // detail carries the consequence a reader cannot guess -- that an over-long
  // request is SHORTENED rather than refused, so the pipeline learns the limit
  // only from the token it got back. `tokenTtlHint` needs no entry: at 156
  // characters it is under `LONG` and reads whole.
  'form.tokenMaxTtlHint': 'form.tokenMaxTtlLead',
  // A hover `title` until now, which `AGENTS.md` forbids for explanation: it is
  // unreachable on touch and invisible to a keyboard. 257 characters of it.
  'fields.configDirectoryTitle': 'fields.configDirectoryLead',
  'fields.defaultRunKindTitle': 'fields.defaultRunKindLead',
  // The configure phase's concurrency (#2499). A hover `title=` on two surfaces
  // until now, at 190 characters -- over `TITLE_EXPLANATION`, so unreachable on
  // touch and invisible to a keyboard. The split puts the mechanism (why it is
  // separate from `parallelism` at all) behind the icon and keeps what the box
  // does, and what leaving it empty means, on screen.
  'fields.configureParallelismTitle': 'fields.configureParallelismLead',
  'fields.ansibleCollectionsHint': 'fields.ansibleCollectionsLead',
  // The ceiling (#2451). A hover `title=` until now, at 168 characters --
  // over `TITLE_EXPLANATION`, so unreachable on touch and invisible to a
  // keyboard. The split also let the detail carry the single-term rule,
  // which until then an operator learned only from a 422 after being
  // refused.
  'fields.hardLimitTitle': 'fields.hardLimitLead',
  // The playbook allow-list (#2527). The lead carries what the list DOES and
  // what leaving it empty means -- the half an operator must not have to hover
  // for, because empty is the OPEN state and reads as the closed one. The
  // mechanism (paths relative to the config directory, the run option becoming
  // a picker, the default having to be a member) goes behind the icon.
  'fields.playbooksTitle': 'fields.playbooksLead',
  // The configure schedule (#2538). The lead carries what the box takes, the
  // switch that makes it live, and what leaving it empty means; the detail
  // carries the field order and the two refusals an operator would otherwise
  // meet as a 422 -- a six-field expression, and anything faster than five
  // minutes.
  'fields.scheduledConfigureCronTitle': 'fields.scheduledConfigureCronLead',
  'variables.vaultFileHint': 'variables.vaultFileLead',
  'variables.vaultFileTemplateHint': 'variables.vaultFileTemplateLead',
  'variables.gitSshHint': 'variables.gitSshLead',
  // Migrated out of a hover `title=` (#2432, following #2413 F15). Each was an
  // explanation of 139-198 characters delivered only on hover, which is
  // unreachable on touch and invisible to a keyboard.
  'fields.ansibleExecutionEnvironmentTitle': 'fields.ansibleExecutionEnvironmentLead',
  'fields.labelsTitle': 'fields.labelsLead',
  'fields.nameTitlePulumi': 'fields.nameTitlePulumiLead',
  // The apply-only / configure-only pair, BARE rather than namespace-qualified:
  // `PhaseSlotFlags` binds `t` to the slot's own namespace, so it calls
  // `t('applyOnlyHint')`, and the suffix match above resolves one entry against
  // both `adminVariableSets.detail.*` and `workspaceDetail.variables.*`. One
  // entry, one wording, two surfaces — which is the argument for a single
  // registry rather than a per-surface split.
  applyOnlyHint: 'applyOnlyLead',
  configureOnlyHint: 'configureOnlyLead',
  // workspaces (the create form)
  'form.namePatternPulumi': 'form.namePatternPulumiLead',
  // ansibleCredentials
  machineHint: 'machineLead',
  // adminBinaryCache — the cache-warm panel (#2486). 349 characters of
  // always-visible prose above the form until now. The lead says what the
  // control does; the detail carries why naming a version is worth it, and the
  // one ecosystem whose artifacts are published per platform.
  'warmAhead.help': 'warmAhead.helpLead',
}

/**
 * Hint strings at or over `LONG` that are deliberately NOT two-tier.
 *
 * Each entry says why, and the gate requires a reason — an empty string fails.
 * The four here are not field hints at all: two are `confirm()` bodies, where an
 * ⓘ cannot be opened because the dialog is modal; one is an empty-state
 * description; and one is a standing explainer block rather than a line under a
 * control.
 */
export const NOT_TIERED: Record<string, string> = {
  'adminDeletedWorkspaces.restoreConfirm':
    'a confirm() body; a modal dialog cannot host a disclosure',
  'adminDeletedWorkspaces.restoreAgainConfirm':
    'a confirm() body; a modal dialog cannot host a disclosure',
  'catalogDetail.orphan.description':
    'an empty-state description, not a hint under a control',
  'adminModuleAutodiscovery.howItWorks':
    'a standing explainer block, which is already the detail tier',
  // Both are the <p> under the Slack panel's <h3> -- a section description,
  // which the two entries above establish is already the detail tier. They
  // crossed the threshold when the fan-out claim was corrected (#2885): the old
  // text sat at 249 characters, one under it. A lead would mean a new catalogue
  // key per engine across every locale, each itself bound by the
  // engine-distinction gate, for a block that is not a hint under a control.
  'phases.terraform.words.slackDescription':
    'a section description under the panel heading, not a hint under a control',
  'phases.pulumi.words.slackDescription':
    'a section description under the panel heading, not a hint under a control',
}
