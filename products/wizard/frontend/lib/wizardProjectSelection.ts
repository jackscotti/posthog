import type {
    WizardProjectOptionApi,
    WizardProjectSelectionApi,
    WizardRunApi,
    WizardRunDetailApi,
} from '../generated/api.schemas'

const EXCLUSION_LABELS: Record<string, string> = {
    'no-projects': 'No app found here',
    library: 'A library, not an app',
    tooling: 'Build or configuration tooling',
    'workspace-root': 'The workspace root, which only holds the other projects',
    'not-applicable': 'This program does not apply to this project',
    'has-posthog': 'PostHog is already installed',
    'unsupported-framework': 'No supported framework found',
    'unsupported-platform': 'This program does not support this platform yet',
    'needs-posthog': 'PostHog is not installed yet',
    'needs-stripe': 'No Stripe SDK found',
    'no-sdks': 'No SDK that this program works with',
    'no-web-frontend': 'No web frontend found',
    'no-llm-calls': 'No LLM calls found',
    'no-mcp-server': 'No MCP server found',
    'no-email-provider': 'No email provider found',
    'no-analytics-sdk': 'No Amplitude, Mixpanel, Segment or Statsig SDK to migrate from',
}

export function wizardProjectPathLabel(path: string): string {
    return path === '.' ? './' : `./${path}`
}

export function wizardProjectExclusionLabel(reason: string | null | undefined): string {
    return (reason && EXCLUSION_LABELS[reason]) || 'Not available for this program'
}

// A finished run can no longer take an answer, whatever its selection says.
export function wizardRunPendingProjectSelection(run: WizardRunApi): WizardProjectSelectionApi | null {
    const active = run.status === 'created' || run.status === 'running'
    return active && run.project_selection?.status === 'pending' ? run.project_selection : null
}

export function wizardEligibleProjects(selection: WizardProjectSelectionApi): WizardProjectOptionApi[] {
    return selection.projects.filter((project) => project.eligible)
}

export function wizardExcludedProjects(selection: WizardProjectSelectionApi): WizardProjectOptionApi[] {
    return selection.projects.filter((project) => !project.eligible)
}

// The default can be a project the program cannot run in, such as the workspace root the run started at.
export function wizardProjectSelectionInitialChoice(selection: WizardProjectSelectionApi): string | null {
    const eligible = wizardEligibleProjects(selection)
    return (eligible.find((project) => project.path === selection.default_project) ?? eligible[0])?.path ?? null
}

// Only a run's details carry its discovery data, so a run from the list shows the answered selection.
export function wizardRunProjectPath(run: WizardRunApi, details: WizardRunDetailApi | null): string | null {
    const discovery = details && details.id === run.id ? details.discovery : null
    return discovery?.selection?.selected_project ?? run.project_selection?.selected_project ?? null
}
