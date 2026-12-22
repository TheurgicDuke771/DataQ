import * as Ant from '@ant-design/icons';
import type { ComponentProps } from 'react';

// Ant Design gives every icon role="img" and its icon name as aria-label, so a button reads as
// "plus New channel" and a menu item as "dashboard Dashboard". These are the same icons, hidden
// from assistive technology unless the caller names one: `<InfoCircleOutlined aria-label="…" />`.
// Import icons from here, never from '@ant-design/icons' (a lint rule says so).

type AntIcon = typeof Ant.PlusOutlined;

function decorative(Icon: AntIcon, name: string): AntIcon {
  function Decorative(props: ComponentProps<AntIcon>) {
    return <Icon aria-hidden={props['aria-label'] === undefined ? true : undefined} {...props} />;
  }
  Decorative.displayName = name;
  return Decorative as unknown as AntIcon;
}
export const AlertOutlined = decorative(Ant.AlertOutlined, 'AlertOutlined');
export const ApartmentOutlined = decorative(Ant.ApartmentOutlined, 'ApartmentOutlined');
export const ApiOutlined = decorative(Ant.ApiOutlined, 'ApiOutlined');
export const AppstoreOutlined = decorative(Ant.AppstoreOutlined, 'AppstoreOutlined');
export const ArrowLeftOutlined = decorative(Ant.ArrowLeftOutlined, 'ArrowLeftOutlined');
export const ArrowRightOutlined = decorative(Ant.ArrowRightOutlined, 'ArrowRightOutlined');
export const BarChartOutlined = decorative(Ant.BarChartOutlined, 'BarChartOutlined');
export const BellOutlined = decorative(Ant.BellOutlined, 'BellOutlined');
export const BuildOutlined = decorative(Ant.BuildOutlined, 'BuildOutlined');
export const CheckCircleFilled = decorative(Ant.CheckCircleFilled, 'CheckCircleFilled');
export const CheckCircleOutlined = decorative(Ant.CheckCircleOutlined, 'CheckCircleOutlined');
export const CheckOutlined = decorative(Ant.CheckOutlined, 'CheckOutlined');
export const ClockCircleOutlined = decorative(Ant.ClockCircleOutlined, 'ClockCircleOutlined');
export const CloseCircleOutlined = decorative(Ant.CloseCircleOutlined, 'CloseCircleOutlined');
export const CloudOutlined = decorative(Ant.CloudOutlined, 'CloudOutlined');
export const CloudServerOutlined = decorative(Ant.CloudServerOutlined, 'CloudServerOutlined');
export const ContainerOutlined = decorative(Ant.ContainerOutlined, 'ContainerOutlined');
export const DashboardOutlined = decorative(Ant.DashboardOutlined, 'DashboardOutlined');
export const DatabaseOutlined = decorative(Ant.DatabaseOutlined, 'DatabaseOutlined');
export const DeleteOutlined = decorative(Ant.DeleteOutlined, 'DeleteOutlined');
export const DeploymentUnitOutlined = decorative(
  Ant.DeploymentUnitOutlined,
  'DeploymentUnitOutlined',
);
export const DesktopOutlined = decorative(Ant.DesktopOutlined, 'DesktopOutlined');
export const DownOutlined = decorative(Ant.DownOutlined, 'DownOutlined');
export const DownloadOutlined = decorative(Ant.DownloadOutlined, 'DownloadOutlined');
export const EditOutlined = decorative(Ant.EditOutlined, 'EditOutlined');
export const ExclamationCircleOutlined = decorative(
  Ant.ExclamationCircleOutlined,
  'ExclamationCircleOutlined',
);
export const EyeInvisibleOutlined = decorative(Ant.EyeInvisibleOutlined, 'EyeInvisibleOutlined');
export const EyeOutlined = decorative(Ant.EyeOutlined, 'EyeOutlined');
export const FallOutlined = decorative(Ant.FallOutlined, 'FallOutlined');
export const FieldTimeOutlined = decorative(Ant.FieldTimeOutlined, 'FieldTimeOutlined');
export const FileOutlined = decorative(Ant.FileOutlined, 'FileOutlined');
export const FileProtectOutlined = decorative(Ant.FileProtectOutlined, 'FileProtectOutlined');
export const FireOutlined = decorative(Ant.FireOutlined, 'FireOutlined');
export const FolderOpenOutlined = decorative(Ant.FolderOpenOutlined, 'FolderOpenOutlined');
export const FolderOutlined = decorative(Ant.FolderOutlined, 'FolderOutlined');
export const GoldOutlined = decorative(Ant.GoldOutlined, 'GoldOutlined');
export const HistoryOutlined = decorative(Ant.HistoryOutlined, 'HistoryOutlined');
export const InboxOutlined = decorative(Ant.InboxOutlined, 'InboxOutlined');
export const InfoCircleOutlined = decorative(Ant.InfoCircleOutlined, 'InfoCircleOutlined');
export const KeyOutlined = decorative(Ant.KeyOutlined, 'KeyOutlined');
export const LineChartOutlined = decorative(Ant.LineChartOutlined, 'LineChartOutlined');
export const LoadingOutlined = decorative(Ant.LoadingOutlined, 'LoadingOutlined');
export const LogoutOutlined = decorative(Ant.LogoutOutlined, 'LogoutOutlined');
export const MenuOutlined = decorative(Ant.MenuOutlined, 'MenuOutlined');
export const MinusCircleOutlined = decorative(Ant.MinusCircleOutlined, 'MinusCircleOutlined');
export const MoonOutlined = decorative(Ant.MoonOutlined, 'MoonOutlined');
export const MoreOutlined = decorative(Ant.MoreOutlined, 'MoreOutlined');
export const NodeIndexOutlined = decorative(Ant.NodeIndexOutlined, 'NodeIndexOutlined');
export const PlayCircleOutlined = decorative(Ant.PlayCircleOutlined, 'PlayCircleOutlined');
export const PlusOutlined = decorative(Ant.PlusOutlined, 'PlusOutlined');
export const ReadOutlined = decorative(Ant.ReadOutlined, 'ReadOutlined');
export const RightOutlined = decorative(Ant.RightOutlined, 'RightOutlined');
export const RiseOutlined = decorative(Ant.RiseOutlined, 'RiseOutlined');
export const RobotOutlined = decorative(Ant.RobotOutlined, 'RobotOutlined');
export const SafetyCertificateOutlined = decorative(
  Ant.SafetyCertificateOutlined,
  'SafetyCertificateOutlined',
);
export const SafetyOutlined = decorative(Ant.SafetyOutlined, 'SafetyOutlined');
export const SearchOutlined = decorative(Ant.SearchOutlined, 'SearchOutlined');
export const StopOutlined = decorative(Ant.StopOutlined, 'StopOutlined');
export const SunOutlined = decorative(Ant.SunOutlined, 'SunOutlined');
export const SwapOutlined = decorative(Ant.SwapOutlined, 'SwapOutlined');
export const SyncOutlined = decorative(Ant.SyncOutlined, 'SyncOutlined');
export const TableOutlined = decorative(Ant.TableOutlined, 'TableOutlined');
export const TeamOutlined = decorative(Ant.TeamOutlined, 'TeamOutlined');
export const ThunderboltOutlined = decorative(Ant.ThunderboltOutlined, 'ThunderboltOutlined');
export const UploadOutlined = decorative(Ant.UploadOutlined, 'UploadOutlined');
export const UserOutlined = decorative(Ant.UserOutlined, 'UserOutlined');
export const WarningOutlined = decorative(Ant.WarningOutlined, 'WarningOutlined');
