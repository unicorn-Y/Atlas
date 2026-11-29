import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import type { ModelInfo, ProviderState } from '@atlas/backend-adapter';
import ModelConfigSelect, { capabilityBadges, groupModelOptions, modelInputFormats, type ExtendedModelCapabilities } from '../ModelConfigSelect';
import ModelCapabilityEditor, { capabilityPatchFromState, capabilityStateFromModel } from './ModelCapabilityEditor';
import { rulesDocumentText } from './ModelConfigRulesPanel';
import CustomProviderPanel, { EMPTY_PROVIDER_DRAFT, providerDraftPayload } from './CustomProviderPanel';

const provider: ProviderState = {
  id: 'deepseek', label: '深度求索', atlas_provider: 'deepseek', api_mode: 'openai',
  default_base_url: 'https://api.deepseek.com/v1', docs_url: null, notes: null,
  configured: true, base_url: null, key_count: 1, keys: [],
};

const visionModel: ModelInfo = {
  id: 'deepseek/deepseek-v4',
  name: 'DeepSeek V4',
  provider: 'deepseek',
  atlas_provider: 'deepseek',
  capabilities: {
    context_window: 128000,
    supports_tools: true,
    supports_vision: true,
    supports_pdf: true,
    supports_json_schema_output: true,
    input_modalities: ['text', 'image', 'pdf'],
  } as ExtendedModelCapabilities,
};

describe('ModelConfigSelect', () => {
  it('groups models by provider and renders capability badges', () => {
    const groups = groupModelOptions([visionModel], [provider]);
    expect(groups).toHaveLength(1);
    expect(groups[0]).toMatchObject({ providerId: 'deepseek', label: '深度求索' });
    expect(modelInputFormats(visionModel.capabilities)).toEqual(['text', 'image', 'pdf']);
    expect(capabilityBadges(visionModel).map((badge) => badge.key)).toEqual(
      expect.arrayContaining(['image', 'pdf', 'json_schema', 'tools']),
    );

    const html = renderToStaticMarkup(<ModelConfigSelect models={[visionModel]} providers={[provider]} value={visionModel.id} onChange={() => undefined} />);
    expect(html).toContain('深度求索');
    expect(html).toContain('<optgroup');
    expect(html).toContain('DeepSeek V4');
    expect(html).toContain('PDF 输入');
  });
});

describe('ModelConfigRulesPanel', () => {
  it('formats the stored rules document without the schema version', () => {
    const text = rulesDocumentText({ version: 1, personalProviderModelRules: [{ id: 'r1' }] });
    expect(text).toContain('personalProviderModelRules');
    expect(text).not.toContain('"version"');
  });

  it('shows the example when no personal rules exist', () => {
    expect(rulesDocumentText({ version: 1 })).toContain('personalProviderModelRules');
  });
});

describe('ModelCapabilityEditor', () => {
  it('round-trips modality state into an update patch', () => {
    const state = capabilityStateFromModel(visionModel);
    expect(state.inputFormats).toEqual(['text', 'image', 'pdf']);
    const patch = capabilityPatchFromState({ ...state, inputFormats: ['text', 'image', 'video'], supportsJsonSchemaOutput: true });
    expect(patch).toMatchObject({
      input_modalities: ['text', 'image', 'video'],
      supports_vision: true,
      supports_pdf: false,
      supports_video: true,
      supports_audio: false,
      supports_json_schema_output: true,
    });
  });

  it('renders format checkboxes and capability switches', () => {
    const html = renderToStaticMarkup(<ModelCapabilityEditor model={visionModel} onSave={async () => true} />);
    expect(html).toContain('输入格式');
    expect(html).toContain('图片');
    expect(html).toContain('PDF');
    expect(html).toContain('JSON Schema 结构化输出');
    expect(html).toContain('保存模型能力');
    expect(html).toContain('type="checkbox"');
  });
});

describe('CustomProviderPanel', () => {
  it('normalizes a custom provider draft and rejects malformed ids', () => {
    expect(providerDraftPayload({
      ...EMPTY_PROVIDER_DRAFT,
      id: ' Corp-Gateway ', label: ' 公司网关 ', default_base_url: 'https://llm.corp.example/v1/',
    })).toEqual({
      id: 'corp-gateway',
      label: '公司网关',
      api_mode: 'openai',
      default_base_url: 'https://llm.corp.example/v1',
      template: 'custom',
    });
    expect(() => providerDraftPayload({ ...EMPTY_PROVIDER_DRAFT, id: 'Bad ID', label: 'x' })).toThrow();
    expect(() => providerDraftPayload({ ...EMPTY_PROVIDER_DRAFT, id: 'ok', label: '   ' })).toThrow();
  });

  it('renders the create form and account connection controls', () => {
    const html = renderToStaticMarkup(
      <CustomProviderPanel apiBaseUrl="http://127.0.0.1:8000" providers={[provider]} onChanged={() => undefined} />,
    );
    expect(html).toContain('自定义服务商');
    expect(html).toContain('服务商模板');
    expect(html).toContain('创建服务商');
    expect(html).toContain('账号连接');
    expect(html).toContain('OAuth 访问令牌');
  });
});
