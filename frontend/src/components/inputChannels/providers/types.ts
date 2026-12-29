import type { ComponentType, RefObject } from 'react';

/** Provider-owned form state: the keys are those of the backend `public_config`. Opaque to the generic form. */
export type ProviderDraft = Readonly<Record<string, unknown>>;

/** Validation result: field name (`secret.<name>`, or a `public_config` key, optionally `key.index`) -> i18n key. */
export type ProviderErrors = Readonly<Record<string, string>>;

export type InputChannelFormMode = 'create' | 'edit';

/** State of the write-only secret input, owned by the generic form. The typed value is never in React state. */
export interface SecretControl {
  /** DOM id of the input (also the focus target of its validation error, `secret.<name>`). */
  readonly id: string;
  /** Credential field name as the backend declares it. */
  readonly name: string;
  /** The (uncontrolled) input; read once, on submit. */
  readonly inputRef: RefObject<HTMLInputElement | null>;
  /** A secret is already stored (edit mode). */
  readonly hasStored: boolean;
  /** A new secret must be typed before saving. */
  readonly required: boolean;
  /** Required because a field bound to the credentials changed (the stored secret cannot be reused). */
  readonly reentry: boolean;
  /** The user chose to replace the stored secret (or it is required). */
  readonly replacing: boolean;
  readonly onReplacingChange: (replacing: boolean) => void;
}

export interface ProviderConfigFieldsProps {
  readonly mode: InputChannelFormMode;
  readonly draft: ProviderDraft;
  readonly onChange: (next: ProviderDraft) => void;
  /** Translated messages by field name. */
  readonly errors: Readonly<Record<string, string>>;
  readonly disabled: boolean;
  /** One control per credential field, by backend field name. */
  readonly secrets: Readonly<Record<string, SecretControl>>;
}

export interface ProviderSetupStepsProps {
  /** False before the channel exists: the endpoint is created with it. */
  readonly endpointKnown: boolean;
  /** Path of the user guide (`InputChannelProviderUi.docsPath`). */
  readonly docsPath: string;
}

export interface ProviderValidationInput {
  readonly mode: InputChannelFormMode;
  readonly draft: ProviderDraft;
  /** Typed secrets by credential field name ('' when none). Only read here, never stored. */
  readonly secrets: Readonly<Record<string, string>>;
  /** Secrets that must be typed (create, nothing stored, or a credential-bound field changed). */
  readonly secretsRequired: Readonly<Record<string, boolean>>;
}

/** What the generic form needs from a provider. Registered by provider key in `registry.ts`. */
export interface InputChannelProviderUi {
  readonly ConfigFields: ComponentType<ProviderConfigFieldsProps>;
  readonly SetupSteps: ComponentType<ProviderSetupStepsProps>;
  /** Path of the user guide inside the repository documentation. */
  readonly docsPath: string;
  /** i18n key of the sentence saying who can use the agent through this provider. */
  readonly exposureAccessKey: string;
  /** Form state from the stored `public_config` (`null` on create). */
  readonly initialConfig: (stored: Readonly<Record<string, unknown>> | null) => ProviderDraft;
  /** The `public_config` the backend expects, normalised the way the backend stores it. */
  readonly buildPublicConfig: (draft: ProviderDraft) => Record<string, unknown>;
  readonly validate: (input: ProviderValidationInput) => ProviderErrors;
}
