import type { Meta, StoryObj } from '@storybook/react-vite';

import { ExposureNotice } from './ExposureNotice';

const meta = {
  title: 'Input channels/ExposureNotice',
  component: ExposureNotice,
  parameters: { layout: 'padded' },
  tags: ['autodocs'],
  decorators: [
    (Story) => (
      <div className="w-[560px] max-w-full">
        <Story />
      </div>
    ),
  ],
  args: {
    providerName: 'Microsoft Teams bot',
    agent: { id: 1, name: 'Support agent', tool_kinds: ['rag', 'mcp', 'code_interpreter'] },
  },
} satisfies Meta<typeof ExposureNotice>;

export default meta;
type Story = StoryObj<typeof meta>;

export const WithTools: Story = {};

export const AllToolKinds: Story = {
  args: { agent: { id: 2, name: 'Orchestrator', tool_kinds: ['rag', 'mcp', 'a2a', 'code_interpreter', 'agent_tools'] } },
};

export const NoTools: Story = { args: { agent: { id: 3, name: 'Plain agent', tool_kinds: [] } } };

export const NoAgentSelected: Story = { args: { agent: null } };
