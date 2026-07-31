import { RocketOutlined } from '@ant-design/icons';
import { Button } from 'antd';
import type { Meta, StoryObj } from '@storybook/react-vite';
import PageHeader from './PageHeader';

const meta = {
  title: 'Shared/PageHeader',
  component: PageHeader,
  parameters: { layout: 'padded' },
  tags: ['autodocs'],
} satisfies Meta<typeof PageHeader>;

export default meta;
type Story = StoryObj<typeof meta>;

export const Basic: Story = { args: { title: '模型管理' } };

export const WithSubtitle: Story = {
  args: { title: '训练任务', subtitle: '管理 LoRA/QLoRA 微调任务，查看实时进度与检查点' },
};

export const WithIconAndStatus: Story = {
  args: {
    title: '推理服务',
    subtitle: '部署与调用微调后的模型',
    icon: <RocketOutlined />,
    status: { text: '实验', color: 'gold' },
  },
};

export const WithHelpTooltip: Story = {
  args: {
    title: '评估实验室',
    helpTooltip: '对比基础模型和微调模型在问答、结构化抽取场景下的输出效果。',
  },
};

export const WithActions: Story = {
  args: {
    title: '数据集',
    secondaryAction: <Button>导入</Button>,
    primaryAction: <Button type="primary">上传数据集</Button>,
  },
};
