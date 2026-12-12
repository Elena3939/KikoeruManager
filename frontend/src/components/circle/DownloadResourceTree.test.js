import { mount } from '@vue/test-utils'
import { describe, it, expect } from 'vitest'
import DownloadResourceTree from './DownloadResourceTree.vue'

const plan = { rjcode: '原根目录', rootExpanded: true, expandedIds: new Set(), flatRows: [{id:'f',type:'file',name:'文件.txt',depth:0,size_bytes:12}] }
describe('共享文件树展示模式', () => {
  it('隐藏额外根节点时直接平铺文件且支持传输详情', () => {
    const wrapper = mount(DownloadResourceTree, {props:{plan,readonly:true,hideRoot:true},slots:{'row-detail':'传输详情','row-action':'已完成'}})
    expect(wrapper.find('.plan-node-header').exists()).toBe(false)
    expect(wrapper.get('.resource-file-row').attributes('style')).toContain('padding-left: 8px')
    expect(wrapper.text()).toContain('传输详情')
    expect(wrapper.text()).toContain('已完成')
    wrapper.unmount()
  })
  it('默认模式保持根目录和文件大小', () => {
    const wrapper = mount(DownloadResourceTree,{props:{plan,readonly:true}})
    expect(wrapper.get('.plan-node-header').text()).toContain('原根目录')
    expect(wrapper.get('.resource-file-row').text()).toContain('12 B')
    wrapper.unmount()
  })
})

function mountTree(language = 'CHI_HANT') {
  return mount(DownloadResourceTree, {
    props: {
      plan: {
        rjcode: 'RJ01227796',
        language_label: language,
        rootExpanded: true,
        expandedIds: new Set(['folder']),
        selectable_resources: [{ id: 'audio', selected: true }],
        selected_resource_count: 1,
        flatRows: [{ id: 'folder', name: '音频', type: 'dir', depth: 0, checked: true }],
      },
    },
  })
}

describe('下载文件树', () => {
  it('根行和目录行选择与展开独立', async () => {
    const wrapper = mountTree()
    await wrapper.get('.plan-node-header').trigger('click')
    await wrapper.get('button[aria-label="选择 音频"]').trigger('click')
    expect(wrapper.emitted('toggle-all')).toHaveLength(1)
    expect(wrapper.emitted('toggle-row')).toHaveLength(1)
    expect(wrapper.emitted('toggle-root')).toBeUndefined()
    expect(wrapper.emitted('toggle-expand')).toBeUndefined()

    await wrapper.get('button[aria-label="收起作品"]').trigger('click')
    await wrapper.get('button[aria-label="收起目录"]').trigger('click')
    expect(wrapper.emitted('toggle-root')).toHaveLength(1)
    expect(wrapper.emitted('toggle-expand')).toHaveLength(1)
    expect(wrapper.emitted('toggle-all')).toHaveLength(1)
    expect(wrapper.emitted('toggle-row')).toHaveLength(1)
  })

  it.each([
    ['CHI_HANT', '繁体中文'],
    ['CHI_HANS', '简体中文'],
    ['zh', '中文'],
    ['JA', '日语'],
    ['EN', '英语'],
    ['KO', '韩语'],
  ])('语言代码 %s 显示为 %s', (code, label) => {
    expect(mountTree(code).get('.version-tag').text()).toBe(label)
  })
})
