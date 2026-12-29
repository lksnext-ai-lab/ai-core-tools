import type { Meta, StoryObj } from '@storybook/react-vite';

import { MessagingEndpointField } from './MessagingEndpointField';

const meta = {
  title: 'Input channels/MessagingEndpointField',
  component: MessagingEndpointField,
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
    id: 'messaging-endpoint',
    url: 'https://mattin.example.com/public/v1/channels/0b6f1c0e-4c1d-4d6e-9d2f-6f2f1d0f2a11/events',
  },
} satisfies Meta<typeof MessagingEndpointField>;

export default meta;
type Story = StoryObj<typeof meta>;

export const Default: Story = {};

/** The server has no public base URL: the field explains it instead of showing a URL. */
export const PublicUrlNotConfigured: Story = { args: { url: null } };
