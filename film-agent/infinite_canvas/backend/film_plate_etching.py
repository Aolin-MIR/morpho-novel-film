"""Make a moving etched plate from the exact decoded source frames."""
import cv2
import numpy as np


def etched_transition(frames, transition_length):
    height,width=frames[0].shape[:2]
    y,x=np.mgrid[0:height,0:width].astype(np.float32)
    rng=np.random.default_rng(201)
    fiber=cv2.resize(rng.normal(0,1,(max(2,height//8),max(2,width//4))).astype(np.float32),(width,height))
    paper=np.array([160,204,226],np.float32)+(fiber*4+rng.normal(0,1.2,(height,width)))[...,None]
    ink=np.array([56,53,26],np.float32)
    stroke=np.maximum(0,np.cos((x*.69+y*1.13)+.7*fiber))**12
    cross=np.maximum(0,np.cos((x*.78-y*.78)+.68*fiber))**18
    for index,frame in enumerate(frames):
        if index==0:
            yield frame
            continue
        luma=cv2.cvtColor(frame,cv2.COLOR_BGR2GRAY)
        fine=cv2.GaussianBlur(luma,(3,3),.65)
        soft=cv2.GaussianBlur(luma,(0,0),1.9)
        relief=np.abs(fine.astype(np.float32)-soft)
        line=np.clip((relief-1.3)*.063,0,.38)
        light=np.clip((soft.astype(np.float32)-12)/196,0,1)**.7
        shadow=1-light
        weight=np.clip(.68-.49*light+line+.29*stroke*shadow+.19*cross*shadow**1.8,0,1)
        etched=paper+(ink-paper)*weight[...,None]
        etched+=.1*(frame.astype(np.float32)-luma[...,None])
        p=min(1.,index/(transition_length-1))
        eased=p*p*(3-2*p)
        yield np.clip(frame*(1-eased)+etched*eased,0,255).astype(np.uint8)
