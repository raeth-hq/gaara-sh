export interface PictureOptions {
  format?: "png" | "jpeg";
  max_width?: number;
  max_height?: number;
}

export interface Picture {
  readonly width: number;
  readonly height: number;
  readonly screen_width: number;
  readonly screen_height: number;
  readonly format: "png" | "jpeg";
  readonly data: Uint8Array;
}

export interface DesktopResult {
  picture?: Picture;
  windows?: string[];
  [field: string]: unknown;
}

type Button = "left" | "middle" | "right";
type Point = readonly [number, number];

export class Desktop {
  private constructor();
  screenshot(options?: PictureOptions): Promise<Picture>;
  click(picture: Picture, x: number, y: number, button?: Button, after?: PictureOptions): Promise<DesktopResult>;
  double_click(picture: Picture, x: number, y: number, button?: Button, after?: PictureOptions): Promise<DesktopResult>;
  drag(picture: Picture, from: Point, to: Point, after?: PictureOptions): Promise<DesktopResult>;
  move(picture: Picture, x: number, y: number, after?: PictureOptions): Promise<DesktopResult>;
  scroll(picture: Picture, x: number, y: number, dx: number, dy: number, after?: PictureOptions): Promise<DesktopResult>;
  type(text: string, after?: PictureOptions): Promise<DesktopResult>;
  key(keys: string, after?: PictureOptions): Promise<DesktopResult>;
  windows(after?: PictureOptions): Promise<DesktopResult & { windows: string[] }>;
  open_url(url: string, after?: PictureOptions): Promise<DesktopResult>;
}
