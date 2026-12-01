import type {
    WizardProjectOptionApi,
    WizardProjectSelectionApi,
    WizardRunApi,
    WizardRunDetailApi,
} from '../generated/api.schemas'
import {
    wizardProjectExclusionLabel,
    wizardProjectSelectionInitialChoice,
    wizardRunPendingProjectSelection,
    wizardRunProjectPath,
} from './wizardProjectSelection'
import { wizardRunOutcomeDetails } from './wizardRunOutcomeCatalog'

function option(path: string, eligible = true): WizardProjectOptionApi {
    return {
        path,
        framework: eligible ? 'nextjs' : null,
        framework_name: eligible ? 'Next.js' : null,
        eligible,
        exclusion_reason: eligible ? null : 'library',
        is_main_app: false,
    }
}

function selection(overrides: Partial<WizardProjectSelectionApi> = {}): WizardProjectSelectionApi {
    return {
        status: 'pending',
        program_id: 'posthog-integration',
        projects: [option('.', false), option('apps/web'), option('apps/api')],
        default_project: 'apps/web',
        selected_project: null,
        asked_at: '2026-08-26T10:00:00Z',
        expires_at: '2026-08-26T10:05:00Z',
        answered_at: null,
        ...overrides,
    }
}

const UNKNOWN_EXCLUSION_LABEL = 'Not available for this program'

function run(overrides: Partial<WizardRunApi>): WizardRunApi {
    return { status: 'running', project_selection: null, ...overrides } as WizardRunApi
}

describe('wizardProjectSelection', () => {
    test.each([
        ['a running run with a pending selection', 'running', 'pending', true],
        ['a queued run with a pending selection', 'created', 'pending', true],
        ['a canceled run whose selection never got an answer', 'cancelled', 'pending', false],
        ['an answered selection', 'running', 'answered', false],
        ['an expired selection', 'running', 'expired', false],
    ] as const)('asks for a project only for %s', (_name, runStatus, selectionStatus, asks) => {
        const pending = selection({ status: selectionStatus })

        expect(wizardRunPendingProjectSelection(run({ status: runStatus, project_selection: pending }))).toBe(
            asks ? pending : null
        )
    })

    test.each([
        ['the default project when the program can run in it', 'apps/web', 'apps/web'],
        ['the first eligible project when the default is excluded', '.', 'apps/web'],
        ['the first eligible project when the default is not listed', 'apps/gone', 'apps/web'],
    ])('preselects %s', (_name, defaultProject, expected) => {
        expect(wizardProjectSelectionInitialChoice(selection({ default_project: defaultProject }))).toBe(expected)
    })

    test('preselects nothing when no project is eligible', () => {
        expect(wizardProjectSelectionInitialChoice(selection({ projects: [option('.', false)] }))).toBeNull()
    })

    test('reads the project a run works in from its details, then from the answer', () => {
        const answered = selection({ status: 'answered', selected_project: 'apps/api' })
        const listed = run({ id: 'run-1', project_selection: answered })
        const details = {
            ...listed,
            discovery: { selection: { selected_project: 'apps/web' } },
        } as WizardRunDetailApi

        expect(wizardRunProjectPath(listed, details)).toBe('apps/web')
        expect(wizardRunProjectPath(listed, null)).toBe('apps/api')
        expect(wizardRunProjectPath(listed, { ...details, id: 'run-2' })).toBe('apps/api')
        expect(wizardRunProjectPath(run({ project_selection: selection() }), null)).toBeNull()
    })

    test('words a reason the app does not know without showing the code', () => {
        expect(wizardProjectExclusionLabel('needs-stripe')).toBe('No Stripe SDK found')
        expect(wizardProjectExclusionLabel('some-new-reason')).toBe(UNKNOWN_EXCLUSION_LABEL)
        expect(wizardProjectExclusionLabel(null)).toBe(UNKNOWN_EXCLUSION_LABEL)
    })
})

describe('wizardRunOutcomeDetails', () => {
    test.each([
        ['no-projects', 'The setup agent found no app in this repository.'],
        ['some-new-reason', 'The setup agent found nothing in this repository that this program can set up.'],
        [null, 'The setup agent found nothing in this repository that this program can set up.'],
    ])('explains a run with nothing to set up for reason %s', (reason, description) => {
        const details = wizardRunOutcomeDetails({ outcome: 'nothing_to_set_up', outcome_reason: reason })

        expect(details?.title).toBe('Nothing to set up')
        expect(details?.description).toBe(description)
        expect(details?.resolution).toBeTruthy()
    })

    test('has nothing to say about a run that did its work', () => {
        expect(wizardRunOutcomeDetails({ outcome: null, outcome_reason: null })).toBeNull()
    })
})
