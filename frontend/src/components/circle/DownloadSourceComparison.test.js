import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import DownloadSourceComparison from './DownloadSourceComparison.vue'

function plan(rjcode, source, count = 0, language = '') {
  const resource = { id: rjcode, rjcode, complete: true, language_tag: language }
  return {
    rjcode,
    canonical_rjcode: 'RJ123456',
    source_provider: source,
    selectable_resources: [resource],
    selected_resource_count: count,
    flatRows: [{ id: rjcode, depth: 0, name: '资源', type: 'file', resource }],
  }
}

function mountComparison(plans, modelValue) {
  return mount(DownloadSourceComparison, {
    props: { plans, modelValue, showSourceHints: true },
    global: {
      stubs: {
        AppDropdown: true,
        ElPopover: { template: '<div><slot name="reference" /><slot /></div>' },
      },
    },
  })
}

describe('下载来源行内提示', () => {
  it('只把同一精确 RJ 的可用备选来源标在灰色行上', () => {
    const original = plan('RJ123456', 'asmr.one')
    const yaas = plan('RJ123457', 'imoutoheaven', 0, '简体中文')
    yaas.language_label = '未知语言'
    const sheet = plan('RJ123457', 'link_sheet')
    const incomplete = plan('RJ123458', 'imoutoheaven')
    incomplete.selectable_resources[0].complete = false
    const wrapper = mountComparison([original, { ...yaas, sourcePreviews: [yaas, sheet] }, incomplete], 'asmr.one')
    const missing = wrapper.findAll('.missing-source-entry')
    expect(missing.map(row => row.get('.plan-node-header .tree-name').text())).toEqual(['RJ123457'])
    expect(missing[0].get('.plan-node-header').classes()).toContain('is-unavailable')
    expect(missing[0].findAll('.source-picker-option').map(option => option.text())).toEqual([
      expect.stringContaining('YAAS'),
      expect.stringContaining('妙蛙种子'),
    ])
    expect(missing[0].get('.source-picker-option').text()).toContain('RJ123457')
    expect(missing[0].get('.source-picker-option').text()).toContain('简体中文')
    expect(missing[0].get('.source-picker-option').text()).toContain('1 项资源')
    const sourceTrigger = missing[0].get('.source-picker-trigger').element
    const rootHeader = sourceTrigger.closest('.plan-node-header')
    const headerChildren = [...rootHeader.children]
    const languageIndex = headerChildren.findIndex(element => element.classList.contains('version-tag'))
    const sourceIndex = headerChildren.findIndex(element => element.contains(sourceTrigger))
    const sizeIndex = headerChildren.findIndex(element => element.classList.contains('tree-size'))
    expect(sourceIndex).toBe(languageIndex + 1)
    expect(sizeIndex).toBe(sourceIndex + 1)
  })

  it('将原始中文语言代码显示为原有中文名称', () => {
    const original = plan('RJ123456', 'asmr.one')
    const yaas = plan('RJ123457', 'imoutoheaven', 0, 'zh-CN')
    yaas.language_label = 'zh-CN'
    const wrapper = mountComparison([original, { ...yaas, sourcePreviews: [yaas] }], 'asmr.one')

    expect(wrapper.get('.source-picker-option').text()).toContain('简体中文')
    expect(wrapper.get('.source-picker-option').text()).not.toContain('zh')
  })

  it('精确作品的繁体语言优先于文件推断的通用中文', () => {
    const original = plan('RJ123456', 'asmr.one')
    const yaas = plan('RJ01227796', 'imoutoheaven', 0, 'zh')
    const entry = { ...yaas, language_label: 'CHI_HANT', sourcePreviews: [yaas] }
    const wrapper = mountComparison([original, entry], 'asmr.one')
    expect(wrapper.get('.source-picker-option').text()).toContain('繁体中文')
    expect(wrapper.get('.source-picker-option').text()).not.toContain('简体中文')
  })

  it('通用中文代码不推断为简体', () => {
    const original = plan('RJ123456', 'asmr.one')
    const yaas = plan('RJ123457', 'imoutoheaven', 0, 'zh')
    const wrapper = mountComparison([original, { ...yaas, sourcePreviews: [yaas] }], 'asmr.one')
    expect(wrapper.get('.source-picker-option').text()).toContain('中文')
    expect(wrapper.get('.source-picker-option').text()).not.toContain('简体中文')
  })

  it('没有作品计划的下载源不显示在站点选择器中', () => {
    const yaas = plan('RJ123456', 'imoutoheaven')
    const wrapper = mountComparison([{ ...yaas, sourcePreviews: [yaas] }], 'asmr.one')
    const options = wrapper.getComponent({ name: 'AppDropdown' }).props('options')
    expect(options.map(option => option.value)).toEqual(['imoutoheaven'])
  })

  it('点浮层来源后选择该来源并切换站点', async () => {
    const asmr = plan('RJ123456', 'asmr.one')
    const yaas = plan('RJ123457', 'imoutoheaven')
    const entry = { ...yaas, sourcePreviews: [yaas] }
    const wrapper = mountComparison([asmr, entry], 'asmr.one')
    await wrapper.get('.source-picker-option').trigger('click')
    expect(wrapper.emitted('choose-source')[0]).toEqual([entry, yaas, null])
    expect(wrapper.emitted('update:modelValue')[0]).toEqual(['imoutoheaven'])
  })

  it('切到 YAAS 时提示已选 ASMR.one，且勾选仍可替换来源', async () => {
    const asmr = plan('RJ123456', 'asmr.one', 1)
    const yaas = plan('RJ123456', 'imoutoheaven')
    const entry = {
      ...yaas,
      sourcePreviews: [asmr, yaas],
      sourceStates: { 'asmr.one': asmr },
    }
    const wrapper = mountComparison([entry], 'imoutoheaven')
    expect(wrapper.get('.source-hint-tag').text()).toBe('已选 ASMR.one')
    const resourceCheckbox = wrapper.get('button[aria-label="选择 资源"]')
    expect(resourceCheckbox.attributes('disabled')).toBeUndefined()
    await resourceCheckbox.trigger('click')
    expect(wrapper.emitted('choose-row')[0][0].rjcode).toBe('RJ123456')
    expect(wrapper.emitted('choose-row')[0][1].source_provider).toBe('imoutoheaven')
    await wrapper.setProps({
      plans: [{
        ...entry,
        selected_resource_count: 1,
        sourceStates: { 'asmr.one': asmr },
      }],
    })
    expect(wrapper.get('.source-hint-tag').text()).toBe('已选 ASMR.one')
    await wrapper.setProps({
      plans: [{
        ...entry,
        selected_resource_count: 1,
        sourceStates: { 'asmr.one': { ...asmr, selected_resource_count: 0 } },
      }],
    })
    expect(wrapper.find('.source-hint-tag').exists()).toBe(false)
  })
})
