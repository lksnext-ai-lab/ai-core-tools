import type { Meta, StoryObj } from '@storybook/react-vite';

import { ConnectionTestResult } from './ConnectionTestResult';

const meta = {
  title: 'Input channels/ConnectionTestResult',
  component: ConnectionTestResult,
  parameters: { layout: 'padded' },
  tags: ['autodocs'],
  decorators: [
    (Story) => (
      <div className="w-[480px] max-w-full">
        <Story />
      </div>
    ),
  ],
  args: { status: 'ok' },
} satisfies Meta<typeof ConnectionTestResult>;

export default meta;
type Story = StoryObj<typeof meta>;

export const Ok: Story = {};
export const InvalidCredentials: Story = { args: { status: 'invalid_credentials' } };
export const AccountNotFound: Story = { args: { status: 'account_not_found' } };
export const NetworkError: Story = { args: { status: 'network_error' } };
export const Testing: Story = { args: { status: null, testing: true } };
export const RequestFailed: Story = { args: { status: null, error: 'The connection test failed.' } };
export const NotTested: Story = { args: { status: null } };
