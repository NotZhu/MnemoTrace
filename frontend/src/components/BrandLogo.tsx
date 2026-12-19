import type { SVGProps } from 'react'

export function BrandLogo({ strokeWidth = 1.45, ...props }: SVGProps<SVGSVGElement>) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="1.2 1.2 21.6 21.6"
      fill="none"
      stroke="currentColor"
      strokeWidth={strokeWidth}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      {...props}
    >
      {/* 左侧大脑轮廓与中轴（更舒展的内部留白） */}
      <path d="M12.2 19.6V4.8a2.75 2.75 0 0 0-5.5 0c0 .95.55 1.75 1.45 2.0" />
      <path d="M6.7 4.8C4.0 5.0 3.1 7.5 4.1 9.8" />
      <path d="M4.1 9.8c-1.9 1.4-1.7 4.5.6 5.3.35.12.7.15 1.05.12" />
      <path d="M4.4 15.1c-1.1 2.2.1 4.5 2.3 4.5" />
      <path d="M8.3 17.6a2.3 2.3 0 0 0-1.6 2.0 2.75 2.75 0 0 0 5.5 0" />
      {/* 精简大脑内部沟回，保持小尺寸通透 */}
      <path d="M12.2 9.7c-.6 2.0-3.3 2.7-4.9.9" />
      <path d="M9.1 11.7c-.55.45-.9 1.05-1.05 1.75" />
      {/* 右侧电路走线 */}
      <path d="M12.2 7.8h7.1" />
      <path d="M15.6 7.8V5.4a2.2 2.2 0 0 1 2.1-2.2" />
      <path d="M12.2 12.2h3.3" />
      <path d="M12.2 16.9h5.3a2.2 2.2 0 0 1 2.2 2.2v.4" />
      {/* 右侧实心节点 */}
      <circle cx="17.8" cy="3.2" r="1.25" fill="currentColor" stroke="none" />
      <circle cx="19.7" cy="7.8" r="1.25" fill="currentColor" stroke="none" />
      <circle cx="15.9" cy="12.2" r="1.25" fill="currentColor" stroke="none" />
      <circle cx="19.7" cy="19.7" r="1.25" fill="currentColor" stroke="none" />
    </svg>
  )
}
