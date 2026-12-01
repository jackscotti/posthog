import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { Provider } from 'kea'

import { initKeaTests } from '~/test/init'

import type { WizardProjectOptionApi, WizardProjectSelectionApi } from '../../generated/api.schemas'
import { WizardRunProjectPicker } from './WizardRunProjectPicker'

function option(path: string, exclusionReason: string | null = null): WizardProjectOptionApi {
    return {
        path,
        framework: exclusionReason ? null : 'nextjs',
        framework_name: exclusionReason ? null : 'Next.js',
        eligible: exclusionReason === null,
        exclusion_reason: exclusionReason,
        is_main_app: path === 'apps/web',
    }
}

const selection: WizardProjectSelectionApi = {
    status: 'pending',
    program_id: 'posthog-integration',
    projects: [
        option('.', 'workspace-root'),
        option('apps/web'),
        option('apps/api'),
        option('apps/docs', 'has-posthog'),
    ],
    default_project: 'apps/web',
    selected_project: null,
    asked_at: '2026-08-26T10:00:00Z',
    expires_at: '2026-08-26T10:05:00Z',
    answered_at: null,
}

describe('WizardRunProjectPicker', () => {
    afterEach(cleanup)

    it('offers only the eligible projects and folds away why the others are not available', () => {
        initKeaTests()
        const onSubmit = jest.fn()
        render(
            <Provider>
                <WizardRunProjectPicker
                    selection={selection}
                    choice="apps/web"
                    error={null}
                    submitting={false}
                    onChoose={jest.fn()}
                    onSubmit={onSubmit}
                />
            </Provider>
        )

        expect(screen.getAllByRole('radio')).toHaveLength(2)
        expect(screen.getByLabelText('./apps/web', { selector: '[role="radio"]' })).toBeChecked()
        expect(screen.getByText(/it will default to/)).toHaveTextContent('./apps/web')
        // The framework and the main app mark sit beside the path, outside the radio's name.
        expect(screen.getByText('Next.js, Main app')).toBeInTheDocument()

        expect(screen.queryByText(/PostHog is already installed/)).not.toBeInTheDocument()
        fireEvent.click(screen.getByText('Not available for this program (2)'))
        expect(screen.getByText(/PostHog is already installed/)).toBeInTheDocument()
        expect(screen.getByText(/The workspace root, which only holds the other projects/)).toBeInTheDocument()

        fireEvent.click(screen.getByText('Continue with ./apps/web'))

        expect(onSubmit).toHaveBeenCalledTimes(1)
    })
})
