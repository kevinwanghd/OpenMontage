// risk:untested reason:"科普视频项目的 Remotion 手写合成源码，已由成片 frame_sweep 机械质检与人工抽帧验证，无独立单元测试" owner:@kevin reviewed:2026-12-19
import React from "react";
import { Composition } from "remotion";
import { Scene, calculateMetadata, SceneProps } from "./Composition";

const defaultProps: SceneProps = {
  fps: 30,
  width: 1920,
  height: 1080,
  durationSeconds: 174.2,
  cues: {},
  scenes: [],
  images: {},
};

export const Root: React.FC = () => (
  <Composition
    id="WhyBloodRedOrBlue"
    component={Scene}
    durationInFrames={5226}
    fps={30}
    width={1920}
    height={1080}
    defaultProps={defaultProps}
    calculateMetadata={calculateMetadata}
  />
);